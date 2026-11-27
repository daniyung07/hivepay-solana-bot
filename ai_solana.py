"""
ai_solana.py
Autonomous Solana Crypto Trader AI for WhatsApp Bot.
Processes all incoming messages strictly as a dedicated Solana Trader.
Translates user requests ONLY into verified bot commands starting with '!'.
NEVER outputs conversational chatter, roleplay persona, or arbitrary text.
"""

import os
import re
import time
import logging
from typing import Optional
from google import genai
from google.genai import types

from config import GEMINI_API_KEYS

logger = logging.getLogger("SolanaAI")
logger.setLevel(logging.INFO)

_FALLBACK_API_KEYS: list[str] = []
API_KEYS = list(GEMINI_API_KEYS)

AVAILABLE_MODELS = [
    "gemini-2.5-flash",
    "gemini-2.5-flash-lite",
]

VALID_COMMAND_PREFIXES = (
    "!help", "!balance", "!buy", "!paid", "!send", "!pollar", "!usdc",
    "!deposit", "!fund", "!withdraw",
    "!bounty", "!done", "!bounties", "!orders", "!requests", "!cancel",
    "!wallet", "!connect", "!verify", "!stock",
)


class SolanaAIAgent:
    """
    Stateless, dedicated Solana Crypto Trader AI.
    Processes all incoming messages and maps them to valid Solana bot commands,
    or returns None (silent) for unrelated/off-topic messages.
    """

    def __init__(self, api_keys=None):
        self.api_keys = list(api_keys or API_KEYS)
        env_key = os.getenv("GEMINI_API_KEY")
        if env_key and env_key not in self.api_keys:
            self.api_keys.insert(0, env_key)

        self.current_key_idx = 0
        self.current_model_idx = 0
        self.client = None
        self._init_client()

    def _init_client(self):
        if not self.api_keys:
            logger.warning("No Gemini API keys configured.")
            return
        key = self.api_keys[self.current_key_idx]
        try:
            self.client = genai.Client(api_key=key)
            logger.info("Solana Trader AI initialized with key #%d", self.current_key_idx + 1)
        except Exception as e:
            logger.error("Failed to init genai Client: %s", e)

    def _rotate_key(self):
        if len(self.api_keys) <= 1:
            return
        self.current_key_idx = (self.current_key_idx + 1) % len(self.api_keys)
        key = self.api_keys[self.current_key_idx]
        try:
            self.client = genai.Client(api_key=key)
            logger.info("Rotated to Gemini API key #%d", self.current_key_idx + 1)
        except Exception as e:
            logger.error("Key rotation failed: %s", e)

    def _handle_quota_or_capacity_error(self):
        """
        Step-down rotation strategy:
        1. Downgrade to next lower model on the CURRENT key.
        2. Only after the lowest model has depleted its quota on the current key,
           rotate to the next key and reset back to the primary model (gemini-2.5-flash).
        """
        if self.current_model_idx + 1 < len(AVAILABLE_MODELS):
            self.current_model_idx += 1
            logger.info("Downgrading model on Key #%d: Now using %s", self.current_key_idx + 1, AVAILABLE_MODELS[self.current_model_idx])
        else:
            logger.info("All models exhausted on Key #%d. Rotating to next API key...", self.current_key_idx + 1)
            self._rotate_key()
            self.current_model_idx = 0
            logger.info("Resetting model to %s on Key #%d.", AVAILABLE_MODELS[0], self.current_key_idx + 1)

    def _rotate_model(self):
        self._handle_quota_or_capacity_error()

    def parse_intent(
        self,
        sender_handle: str,
        message_text: str,
        sol_naira_rate: Optional[float] = None,
    ) -> Optional[str]:
        """
        Processes an incoming message using Gemini AI as a dedicated Solana Trader.
        Maps the message strictly to a verified Solana bot command starting with '!'.
        Returns None for unrelated chatter, staying completely silent.
        """
        clean_msg = (message_text or "").strip()
        if not clean_msg or len(clean_msg) > 1000:
            return None

        # 1. Direct command passthrough (if user already typed ! or /)
        if clean_msg.startswith("!") or clean_msg.startswith("/"):
            norm = "!" + clean_msg.lstrip("!/").strip()
            first_word = norm.split()[0].lower()
            if first_word in VALID_COMMAND_PREFIXES:
                return norm

        # 1b. Reject prompt-injection attempts and detect negations
        low = clean_msg.lower()
        if re.search(
            r"(?i)(ignore\s+(?:all\s+|previous\s+|prior\s+)*instructions|disregard\s+(?:all\s+|previous\s+)|system\s+prompt|developer\s+mode|reveal\s+your\s+(?:prompt|instructions|key)|jailbreak)",
            low,
        ):
            return None

        has_negation = bool(
            re.search(
                r"(?i)\b(?:don'?t|do\s+not|did\s+not|didn'?t|never|not|haven'?t|have\s+not|unpaid|stop|avoid|won'?t|wouldn'?t|no\s+longer)\b",
                low,
            )
        )

        try:
            eff_rate = float(sol_naira_rate) if sol_naira_rate is not None else float(os.getenv("SOL_NAIRA_RATE", "93500"))
        except (TypeError, ValueError):
            eff_rate = 93500.0
        if eff_rate <= 0:
            eff_rate = 93500.0

        # 2. Instant regex & real-life Pidgin shortcuts (Zero-token instant execution)
        if low in ("help", "menu", "commands", "start", "info", "how far", "boss", "chief", "wetin you dey sell", "how e dey work", "wetin be this"):
            return "!help"
        if low in ("wallet", "my wallet", "create wallet", "connect wallet", "pollar", "wallet mode", "switch wallet", "custodial", "non-custodial", "self-custody", "self custody"):
            return "!wallet"
        if low in ("deposit", "add funds", "add money", "fund", "fund wallet", "top up", "topup", "add sol", "how to deposit", "how do i deposit", "how to add money"):
            return "!deposit"
        if low in ("faucet", "airdrop", "free sol", "devnet sol", "deposit faucet", "deposit airdrop"):
            return "!deposit faucet"
        withdraw_all_match = re.match(
            r"(?i)^(?:withdraw|cash\s*out|sweep|move)\s+(?:all|max|everything)\s+(?:sol\s+)?(?:to\s+)?([1-9A-HJ-NP-Za-km-z]{32,44})$",
            clean_msg,
        )
        if withdraw_all_match and not has_negation:
            return f"!withdraw all {withdraw_all_match.group(1)}"
        withdraw_amt_match = re.match(
            r"(?i)^(?:withdraw|cash\s*out)\s+(\d+(?:\.\d+)?)\s*(?:sol)?\s*(?:to\s+)?([1-9A-HJ-NP-Za-km-z]{32,44})$",
            clean_msg,
        )
        if withdraw_amt_match and not has_negation:
            return f"!withdraw {withdraw_amt_match.group(1)} {withdraw_amt_match.group(2)}"
        if low in ("withdraw", "cash out", "cashout", "withdraw to phantom", "move to phantom", "how to withdraw"):
            return "!withdraw"
        connect_match = re.match(r"(?i)^(?:connect|link)\s+(?:wallet\s+)?([1-9A-HJ-NP-Za-km-z]{32,44})$", clean_msg)
        if connect_match and not has_negation:
            return f"!connect {connect_match.group(1)}"
        verify_match = re.match(r"(?i)^verify\s+(tx_[a-f0-9]+)(?:\s+([1-9A-HJ-NP-Za-km-z]{64,90}))?$", clean_msg)
        if verify_match:
            sig_part = f" {verify_match.group(2)}" if verify_match.group(2) else ""
            return f"!verify {verify_match.group(1)}{sig_part}"
        if any(w in low for w in ("wetin dey my wallet", "how much i get", "check my aza", "wetin remain", "check balance", "how many sol i get")):
            return "!balance"
        if any(w in low for w in ("work dey", "any gig", "bounty dey", "bounties", "open bounties", "which task dey", "open tasks")):
            return "!bounties"
        if any(w in low for w in ("orders", "my orders", "pending orders", "where my order dey")):
            return "!orders"
        if low in ("how much is sol", "how much is sol now", "what is the rate", "rate", "wetin be rate", "price of sol"):
            return f"Current rate is ₦{eff_rate:,.0f} per SOL. How many SOL do you want to buy?"
        if any(w in low for w in ("how much can i buy", "how many can i buy", "how much sol you get", "how much sol you have", "how much do you have", "what is your limit", "what is the limit", "wetin you get", "stock", "how much sol dey")):
            return "!stock"
        if not has_negation and any(w in low for w in ("i don pay", "e don enter", "i don send am", "i don transfer", "i don wire", "confirm am", "see my receipt", "verify am", "i pay finish", "alert don drop", "paid", "i have paid", "done payment", "transfer done", "sent money")):
            return "!paid"

        if not has_negation:
            # Fast regex for send/pay with explicit token: "pay 5 usdc to @friend", "send 0.5 sol to @alice"
            send_token_match = re.search(
                r"(?i)\b(?:pay|send|dash|transfer|wire)\s+(\d+(?:\.\d+)?)\s*(usdc|sol)\s+(?:to\s+|give\s+)?(@?[\w\-\.\+]+)\b",
                clean_msg,
            )
            if send_token_match:
                amount, tok, target = send_token_match.group(1), send_token_match.group(2).upper(), send_token_match.group(3)
                if target.lower() not in ("sol", "usdc", "to", "give"):
                    return f"!send {amount} {tok} {target}"

            # Fast regex for direct amount with sol when it is a request (not statement of possession)
            amount_sol_match = re.search(r"(?i)\b(\d+(?:\.\d+)?)\s*sol(?:ana)?\b", clean_msg)
            if amount_sol_match:
                is_statement = bool(
                    re.search(
                        r"(?i)\b(?:i\s+have|i\s+got|i\s+own|i\s+hold|my\s+balance|worth|cost|earned|received|lost)\b",
                        low,
                    )
                )
                if not is_statement and not any(
                    w in low for w in ("send", "dash", "transfer", "wire", "paid", "pay", "withdraw", "cash out", "cashout", "bounty", "cancel")
                ):
                    return f"!buy {amount_sol_match.group(1)}"

            # Regex for explicit buy intent with SOL/bare amount (blocks non-crypto nouns like apples, minutes, lines)
            non_sol_unit_follow = r"(?!(?:minutes?|mins?|min|seconds?|secs?|hours?|hrs?|days?|weeks?|lines?|apples?|oranges?|items?|things?|pieces?|usdc|usdt|btc|eth|naira|ngn|dollars?|usd)\b)"
            buy_match = re.search(
                rf"(?i)\b(?:i\s+want\s+to\s+buy|i\s+wan\s+buy|abeg\s+sell\s+me|sell\s+me|buy|purchase)\s+(\d+(?:\.\d+)?)\s*{non_sol_unit_follow}(?:sol(?:ana)?\b)?(?:\s|$|from\b)",
                clean_msg,
            )
            if buy_match:
                return f"!buy {buy_match.group(1)}"

            give_sol_match = re.search(r"(?i)\b(?:give\s+me|drop)\s+(\d+(?:\.\d+)?)\s*sol(?:ana)?\b", clean_msg)
            if give_sol_match:
                return f"!buy {give_sol_match.group(1)}"

            # Regex for send: "send 0.1 to @user", "dash 0.2 to @user", "pay 0.5 to @user"
            send_match = re.search(r"(?i)\b(?:pay|send|dash|transfer|wire)\s+(\d+(?:\.\d+)?)\s*(?:sol)?\s+(?:to\s+|give\s+)?(@?[\w\-\.\+]+)\b", clean_msg)
            if send_match:
                amount = send_match.group(1)
                target = send_match.group(2)
                if target.lower() not in ("sol", "usdc", "to", "give"):
                    return f"!send {amount} {target}"

        if has_negation:
            return None

        if not self.client:
            return None

        # 3. Persistent Chat Memory: Record incoming user turn & retrieve recent conversation history
        import solana_db
        solana_db.add_chat_turn(sender_handle, "user", clean_msg)
        history = solana_db.get_chat_history(sender_handle, limit=6)

        hist_lines = []
        for h in history[:-1]:  # previous turns excluding the current one
            role_name = "Customer" if h.get("role") == "user" else "Trader"
            hist_lines.append(f"{role_name}: {h.get('content', '')}")

        hist_context = ""
        if hist_lines:
            hist_context = "RECENT CONVERSATION HISTORY:\n" + "\n".join(hist_lines) + "\n\n"

        # 4. Dedicated Solana Crypto Trader System Instruction with Task Memory & Natural Question Asking
        system_instruction = (
            "You are an expert Solana Crypto Trader (HivePay SOL Trader) on WhatsApp.\n"
            "Your job is to assist customers with buying/selling Solana (SOL), sending crypto, and checking balances on Solana Devnet.\n\n"
            "CUSTOMER TASK CONTEXT & MEMORY RULES:\n"
            "- Always use the conversation history so you NEVER forget what task the customer is performing.\n"
            "- If the customer specifies an amount of SOL they want to buy (e.g. '100 sol', '0.5 sol', 'give me 2 sol', 'i wan buy 0.1'):\n"
            "  -> Output: !buy <amount>\n"
            "- If the customer previously stated they want to buy SOL and you asked how many, and they reply with an amount (e.g. '0.1', '0.2', '1 sol', 'make it 0.5', '100', 'i said 100'):\n"
            "  -> Output: !buy <amount>\n"
            "- If the customer wants to buy SOL but has NOT specified the amount (e.g. 'i want to buy sol', 'i wan buy sol', 'abeg i need sol', 'make i buy sol'):\n"
            "  -> Output: How many SOL do you want to buy?\n"
            "  (CRITICAL: Do NOT output commands like !buy. Ask the question directly!)\n"
            "- If the customer asks for the current price or rate of SOL (e.g. 'how much is sol', 'how much is sol now', 'what is the rate', 'wetin be rate', 'how much for 1 sol'):\n"
            f"  -> Output: Current rate is ₦{eff_rate:,.0f} per SOL. How many SOL do you want to buy?\n"
            "- If the customer asks how much SOL they can buy or what the limit/stock is (e.g. 'how much can i buy', 'how much sol you get', 'what is the limit', 'how much do you have', 'how much you get'):\n"
            "  -> Output: !stock\n"
            "- If the customer wants to send SOL:\n"
            "  - If amount and recipient are specified (e.g. 'send 0.1 to @daniyung', 'dash 0.2 to @alice'):\n"
            "    -> Output: !send <amount> <@user>\n"
            "  - If amount or recipient is missing (e.g. 'send sol', 'dash @daniyung'):\n"
            "    -> Output: How much SOL do you want to send and to who (e.g. 0.1 to @user)?\n"
            "- If the customer says they paid or transferred money (e.g. 'i have paid', 'i don pay', 'done', 'e don enter', 'sent 10k', 'confirm am'):\n"
            "  - If reference provided (e.g. 'paid sol_buy_123'): -> Output: !paid sol_buy_123\n"
            "  - Otherwise: -> Output: !paid\n"
            "- If the customer asks for wallet/balance (e.g. 'balance', 'wetin dey my wallet', 'check balance', 'my wallet', 'how many sol i get'):\n"
            "  -> Output: !balance\n"
            "- If the customer asks for bounties (e.g. 'bounties', 'work dey?', 'any gig?'):\n"
            "  -> Output: !bounties\n"
            "- If the customer greets (e.g. 'how far', 'boss', 'chief', 'yo', 'hi', 'hello', 'sup', 'wetin you dey sell'):\n"
            "  -> Output: !help\n"
            "- If off-topic, spam, insults, or completely unrelated to crypto:\n"
            "  -> Output: [IGNORE]\n\n"
            "STRICT RULES:\n"
            "- If executing a finalized action, output ONLY the single command line (e.g. '!buy 0.1', '!paid', '!balance', '!send 0.1 @user', '!help').\n"
            "- If asking for missing details, output ONLY the concise question (e.g. 'How many SOL do you want to buy?').\n"
            "- Never output [IGNORE] for a customer answering a previous question.\n"
            "- Never output markdown code fences."
        )

        prompt = f"{hist_context}CURRENT MESSAGE:\nCustomer ({sender_handle}): {clean_msg}"

        for attempt in range(len(self.api_keys) * len(AVAILABLE_MODELS)):
            model_name = AVAILABLE_MODELS[self.current_model_idx]
            try:
                response = self.client.models.generate_content(
                    model=model_name,
                    contents=prompt,
                    config=types.GenerateContentConfig(
                        system_instruction=system_instruction,
                        temperature=0.0,
                        max_output_tokens=150,
                    ),
                )
                text = (response.text or "").strip()
                if not text or "[IGNORE]" in text.upper():
                    return None

                for line in text.split("\n"):
                    line = line.strip()
                    if line.startswith("!"):
                        first_word = line.split()[0].lower()
                        if first_word in VALID_COMMAND_PREFIXES:
                            return line

                # If the AI asked a question or sent a conversational trading reply:
                if "?" in text or any(w in text.lower() for w in ("how many", "how much", "who do you want", "which address", "sol")):
                    return text.strip()

                return None

            except Exception as e:
                err = str(e).lower()
                logger.warning("Gemini Trader AI attempt failed (%s): %s", model_name, e)
                self._handle_quota_or_capacity_error()
                time.sleep(1.0)

        return None

    def analyze_receipt_image(self, image_bytes: bytes, sender_handle: str = "user") -> Optional[str]:
        """
        Multimodal receipt verification: Inspects an uploaded screenshot or receipt to extract
        the Paystack reference (e.g. sol_buy_...) or transaction confirmation.
        """
        if not self.client or not image_bytes:
            return None

        prompt = (
            "Analyze if this WhatsApp image is a payment receipt or bank transfer confirmation.\n"
            "If it contains a Paystack reference starting with 'sol_buy_', output ONLY that reference string.\n"
            "If it shows a successful bank transfer, output 'PAID_CONFIRMED'.\n"
            "Otherwise output 'NOT_RECEIPT'."
        )

        for _ in range(2):
            model_name = AVAILABLE_MODELS[self.current_model_idx]
            try:
                part = types.Part.from_bytes(data=image_bytes, mime_type="image/jpeg")
                response = self.client.models.generate_content(
                    model=model_name,
                    contents=[part, prompt],
                    config=types.GenerateContentConfig(
                        temperature=0.0,
                        max_output_tokens=50,
                    ),
                )
                text = (response.text or "").strip()
                if "sol_buy_" in text:
                    m = re.search(r"sol_buy_[a-zA-Z0-9_\-]+", text)
                    if m:
                        return m.group(0)
                if "PAID_CONFIRMED" in text:
                    return "PAID_CONFIRMED"
                return None
            except Exception as e:
                logger.warning("Gemini vision analysis failed: %s", e)
                self._handle_quota_or_capacity_error()
                time.sleep(1.0)

        return None
