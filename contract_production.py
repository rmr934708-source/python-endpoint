import os
import sys
import logging
import time
from web3 import Web3
from web3.exceptions import ContractLogicError
from fastapi import FastAPI, HTTPException, Body
from pydantic import BaseModel
from typing import Optional
import uvicorn

# Set up logging for production (logs to file and console)
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(levelname)s - %(message)s',
    handlers=[
        logging.FileHandler('unwrap_weth_api.log'),  # Log to file
        logging.StreamHandler(sys.stdout)  # Also print to console
    ]
)
logger = logging.getLogger(__name__)

app = FastAPI(title="WETH Unwrapper API", description="API to unwrap WETH to ETH on Ethereum Mainnet", version="1.0.0")

# Minimal WETH ABI for withdraw and balanceOf functions (full ABI from Etherscan)
WETH_ABI = [
    {
        "constant": False,
        "inputs": [{"name": "wad", "type": "uint256"}],
        "name": "withdraw",
        "outputs": [],
        "payable": False,
        "stateMutability": "nonpayable",
        "type": "function"
    },
    {
        "constant": True,
        "inputs": [{"name": "", "type": "address"}],
        "name": "balanceOf",
        "outputs": [{"name": "", "type": "uint256"}],
        "payable": False,
        "stateMutability": "view",
        "type": "function"
    }
]

class UnwrapRequest(BaseModel):
    amount_eth: float  # Amount in ETH to unwrap
    weth_address: Optional[str] = '0xC02aaA39b223FE8D0A0e5C4F27eAD9083C756Cc2'  # Default WETH mainnet

def load_config() -> dict:
    """Load configuration from environment variables with defaults."""
    private_key = os.getenv('PRIVATE_KEY')
    infura_url = os.getenv('INFURA_URL')
    chain_id = int(os.getenv('CHAIN_ID', '1'))  # Default to mainnet (1)

    if not all([private_key, infura_url]):
        logger.error("Error: Set PRIVATE_KEY and INFURA_URL in the environment!")
        raise HTTPException(status_code=500, detail="Missing required environment variables")

    return {
        'private_key': private_key,
        'infura_url': infura_url,
        'chain_id': chain_id
    }

def connect_to_web3(infura_url: str) -> Web3:
    """Connect to Ethereum node with retry logic."""
    w3 = Web3(Web3.HTTPProvider(infura_url))
    max_retries = 3
    for attempt in range(max_retries):
        if w3.is_connected():
            logger.info("Successfully connected to Ethereum node.")
            return w3
        logger.warning(f"Connection attempt {attempt + 1} failed. Retrying...")
        time.sleep(2)  # Wait before retry
    raise HTTPException(status_code=500, detail="Could not connect to Ethereum node after retries")

def get_wallet_address(private_key: str) -> str:
    """Derive wallet address from private key securely."""
    try:
        account = Web3().eth.account.from_key(private_key)
        logger.info(f"Wallet: {account.address}")
        return account.address
    except ValueError as e:
        logger.error(f"Invalid private key: {e}")
        raise HTTPException(status_code=400, detail="Invalid private key")

def get_contract(w3: Web3, weth_address: str) -> any:
    """Create WETH contract instance."""
    try:
        return w3.eth.contract(
            address=Web3.to_checksum_address(weth_address),
            abi=WETH_ABI
        )
    except Exception as e:
        logger.error(f"Failed to create contract instance: {e}")
        raise HTTPException(status_code=500, detail="Failed to create contract instance")

def check_balance(contract: any, wallet_address: str, w3: Web3) -> float:
    """Check and log WETH balance."""
    try:
        balance_wei = contract.functions.balanceOf(wallet_address).call()
        balance_eth = w3.from_wei(balance_wei, 'ether')
        logger.info(f"WETH Balance: {balance_eth} ETH equivalent")
        return float(balance_eth)
    except Exception as e:
        logger.error(f"Failed to check balance: {e}")
        raise HTTPException(status_code=500, detail="Failed to check balance")

def validate_and_convert_amount(amount_eth: float, balance_eth: float, w3: Web3) -> int:
    """Validate amount input and convert to Wei."""
    if amount_eth <= 0:
        raise HTTPException(status_code=400, detail="Amount must be greater than 0")
    if amount_eth > balance_eth:
        raise HTTPException(status_code=400, detail=f"Amount {amount_eth} exceeds balance {balance_eth}")
    try:
        return w3.to_wei(amount_eth, 'ether')
    except ValueError as e:
        logger.error(f"Invalid amount conversion: {e}")
        raise HTTPException(status_code=400, detail="Invalid amount conversion")

def build_and_send_tx(w3: Web3, contract: any, wallet_address: str, amount_wei: int, private_key: str, chain_id: int, nonce: int) -> str:
    """Build, sign, and send transaction with gas estimation and error handling."""
    try:
        gas_price = w3.eth.gas_price
        gas_estimate = contract.functions.withdraw(amount_wei).estimate_gas({'from': wallet_address})
        gas_limit = int(gas_estimate * 1.2)  # 20% buffer for safety

        tx = contract.functions.withdraw(amount_wei).build_transaction({
            'from': wallet_address,
            'nonce': nonce,
            'gas': gas_limit,
            'gasPrice': gas_price,
            'chainId': chain_id  # Production: Mainnet (1)
        })

        signed_tx = w3.eth.account.sign_transaction(tx, private_key)
        tx_hash = w3.eth.send_raw_transaction(signed_tx.rawTransaction)
        
        logger.info(f"Transaction sent! Hash: {tx_hash.hex()}")
        return tx_hash.hex()
    except ContractLogicError as e:
        logger.error(f"Contract error (e.g., insufficient balance or approval): {e}")
        raise HTTPException(status_code=400, detail="Contract error: insufficient balance or approval")
    except ValueError as e:
        logger.error(f"Value error (e.g., gas estimation failed): {e}")
        raise HTTPException(status_code=500, detail="Transaction value error")
    except Exception as e:
        logger.error(f"Transaction failed: {e}")
        raise HTTPException(status_code=500, detail="Transaction failed")

@app.post("/unwrap")
async def unwrap_weth(request: UnwrapRequest = Body(...)):
    """Endpoint to unwrap WETH to ETH."""
    try:
        config = load_config()
        w3 = connect_to_web3(config['infura_url'])
        wallet_address = get_wallet_address(config['private_key'])
        contract = get_contract(w3, request.weth_address)
        
        balance_eth = check_balance(contract, wallet_address, w3)
        
        amount_wei = validate_and_convert_amount(request.amount_eth, balance_eth, w3)
        logger.info(f"Unwrapping {request.amount_eth} ETH ({amount_wei} Wei)...")
        
        nonce = w3.eth.get_transaction_count(wallet_address)
        tx_hash = build_and_send_tx(w3, contract, wallet_address, amount_wei, config['private_key'], config['chain_id'], nonce)
        
        return {
            "success": True,
            "tx_hash": tx_hash,
            "etherscan_url": f"https://etherscan.io/tx/{tx_hash}",
            "unwrapped_amount_eth": request.amount_eth,
            "wallet_address": wallet_address
        }
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Unexpected error: {e}")
        raise HTTPException(status_code=500, detail="Internal server error")

@app.get("/health")
async def health_check():
    """Health check endpoint."""
    return {"status": "healthy", "service": "WETH Unwrapper API"}

if __name__ == "__main__":
    uvicorn.run(app, host="0.0.0.0", port=8000)