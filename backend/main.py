from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel
from typing import Optional
import httpx
from datetime import datetime

app = FastAPI()

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

transactions = {}
MEMPOOL_API = "https://mempool.space/testnet4/api"

# ─── Модели ───────────────────────────────────────────────

class SendRequest(BaseModel):
    recipient: str
    amount: int        # сатоши
    fee_rate: Optional[int] = None
    wif: str

class RBFRequest(BaseModel):
    txid: str
    new_fee_rate: int
    wif: str

# ─── Утилиты ──────────────────────────────────────────────

def get_address_from_wif(wif: str) -> str:
    from bitcoinlib.keys import Key
    k = Key(wif, network="testnet")
    return k.address(script_type="p2wpkh", encoding="bech32")

async def get_recommended_fee():
    async with httpx.AsyncClient() as client:
        try:
            r = await client.get(f"{MEMPOOL_API}/v1/fees/recommended")
            return r.json().get("hourFee", 5)
        except:
            return 5

async def get_utxos_from_mempool(address: str):
    async with httpx.AsyncClient() as client:
        r = await client.get(f"{MEMPOOL_API}/address/{address}/utxo")
        if r.status_code != 200:
            raise HTTPException(status_code=400, detail="Не удалось получить UTXO")
        utxos = r.json()
        if not utxos:
            raise HTTPException(status_code=400, detail="Нет доступных UTXO — пополни баланс")
        return utxos

async def broadcast_tx(raw_tx: str):
    async with httpx.AsyncClient() as client:
        r = await client.post(f"{MEMPOOL_API}/tx", content=raw_tx)
        if r.status_code != 200:
            raise HTTPException(status_code=400, detail=f"Ошибка broadcast: {r.text}")
        return r.text.strip()

async def get_tx_status(txid: str):
    async with httpx.AsyncClient() as client:
        r = await client.get(f"{MEMPOOL_API}/tx/{txid}")
        if r.status_code != 200:
            return None
        return r.json()

def build_and_sign_tx(wif: str, recipient: str, amount_sat: int, fee_rate: int, utxos: list):
    from bitcoinlib.transactions import Transaction
    from bitcoinlib.keys import Key

    key = Key(wif, network="testnet")
    sender_address = key.address(script_type="p2wpkh", encoding="bech32")

    total_input = sum(u["value"] for u in utxos)

    # Размер p2wpkh транзакции
    estimated_size = 10 + 68 * len(utxos) + 31 * 2 + 10
    fee = fee_rate * estimated_size

    if total_input < amount_sat + fee:
        raise HTTPException(
            status_code=400,
            detail=f"Недостаточно средств. Баланс: {total_input} sat, нужно: {amount_sat + fee} sat"
        )

    change = total_input - amount_sat - fee

    t = Transaction(network="testnet", witness_type="segwit")

    # Добавляем входы — без script_type, библиотека сама определяет
    for u in utxos:
        t.add_input(
            prev_txid=u["txid"],
            output_n=u["vout"],
            keys=key,
            value=u["value"],
            witness_type="segwit",
            sequence=0xFFFFFFFD  # RBF enabled
        )

    # Выход получателю
    t.add_output(value=amount_sat, address=recipient)

    # Сдача
    if change > 546:
        t.add_output(value=change, address=sender_address)

    t.sign()

    if not t.verify():
        raise Exception("Ошибка подписи транзакции")

    return t.raw_hex(), estimated_size

# ─── Эндпоинты ────────────────────────────────────────────

@app.get("/")
async def root():
    return {"status": "BTC On-ramp API работает"}

@app.get("/fee")
async def get_fee():
    fee = await get_recommended_fee()
    return {"fee_rate": fee}

@app.post("/send")
async def send_transaction(req: SendRequest):
    try:
        address = get_address_from_wif(req.wif)
        fee_rate = req.fee_rate or await get_recommended_fee()
        utxos = await get_utxos_from_mempool(address)
        tx_hex, size = build_and_sign_tx(req.wif, req.recipient, req.amount, fee_rate, utxos)
        txid = await broadcast_tx(tx_hex)

        transactions[txid] = {
            "txid": txid,
            "timestamp": datetime.utcnow().isoformat(),
            "recipient": req.recipient,
            "amount": req.amount,
            "fee_rate": fee_rate,
            "size": size,
            "confirmations": 0,
            "status": "pending",
            "replaced_by": None,
            "replaces": None,
        }

        return transactions[txid]

    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

@app.post("/rbf")
async def replace_by_fee(req: RBFRequest):
    if req.txid not in transactions:
        raise HTTPException(status_code=404, detail="Транзакция не найдена")

    old_tx = transactions[req.txid]

    if old_tx["confirmations"] > 0:
        raise HTTPException(status_code=400, detail="Транзакция уже подтверждена")

    if req.new_fee_rate <= old_tx["fee_rate"]:
        raise HTTPException(status_code=400, detail="Новая комиссия должна быть выше старой")

    try:
        address = get_address_from_wif(req.wif)
        utxos = await get_utxos_from_mempool(address)
        tx_hex, size = build_and_sign_tx(req.wif, old_tx["recipient"], old_tx["amount"], req.new_fee_rate, utxos)
        new_txid = await broadcast_tx(tx_hex)

        transactions[req.txid]["status"] = "replaced"
        transactions[req.txid]["replaced_by"] = new_txid

        transactions[new_txid] = {
            "txid": new_txid,
            "timestamp": datetime.utcnow().isoformat(),
            "recipient": old_tx["recipient"],
            "amount": old_tx["amount"],
            "fee_rate": req.new_fee_rate,
            "size": size,
            "confirmations": 0,
            "status": "pending",
            "replaced_by": None,
            "replaces": req.txid,
        }

        return {
            "new_txid": new_txid,
            "old_txid": req.txid,
            "new_fee_rate": req.new_fee_rate
        }

    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

@app.get("/transactions")
async def get_transactions():
    for txid, tx in transactions.items():
        if tx["status"] == "pending":
            status = await get_tx_status(txid)
            if status and status.get("status", {}).get("confirmed"):
                tx["confirmations"] = 1
                tx["status"] = "confirmed"
    return list(transactions.values())

@app.get("/transactions/{txid}")
async def get_transaction(txid: str):
    if txid not in transactions:
        raise HTTPException(status_code=404, detail="Не найдена")
    tx = transactions[txid]
    status = await get_tx_status(txid)
    if status and status.get("status", {}).get("confirmed"):
        tx["confirmations"] = 1
        tx["status"] = "confirmed"
    return tx