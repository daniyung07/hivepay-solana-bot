"""
ai_solana.py
Autonomous Solana Crypto Trader AI for WhatsApp Bot.
Processes all incoming messages strictly as a dedicated Solana Trader.
Translates user requests ONLY into verified bot commands starting with '!'.
NEVER outputs conversational chatter, roleplay persona, or arbitrary text.
"""

import json
import os
import re
import time
import logging
from typing import Any, Dict, Optional
from google import genai
from google.genai import types

from config import GEMINI_API_KEYS
import swap_engine

logger = logging.getLogger("SolanaAI")
logger.setLevel(logging.INFO)

_FALLBACK_API_KEYS: list[str] = []
API_KEYS = list(GEMINI_API_KEYS)

AVAILABLE_MODELS = [
    "gemini-2.5-flash",
    "gemini-2.5-flash-lite",
]

VALID_COMMAND_PREFIXES = (
    "!start", "!help", "!balance", "!buy", "!price", "!paid", "!send", "!pollar", "!usdc",
    "!deposit", "!fund", "!withdraw", "!swap", "!convert", "!tokens", "!coins", "!sell", "!payout",
    "!bounty", "!done", "!bounties", "!orders", "!requests", "!cancel",
    "!wallet", "!connect", "!verify", "!stock",
)

_NUMBER_WORDS = {
    "one": "1",
    "two": "2",
    "three": "3",
    "four": "4",
    "five": "5",
    "six": "6",
    "seven": "7",
    "eight": "8",
    "nine": "9",
    "ten": "10",
    "half": "0.5",
    "quarter": "0.25",
}


def _replace_number_words(text: str) -> str:
    """Convert English quantity words (one..ten, half, quarter) to digits for deterministic intent parsing."""
    if not text:
        return ""
    out = re.sub(r"(?i)\b(?:a\s+half|half\s+(?:a|of\s+a))\b", "0.5", text)
    out = re.sub(r"(?i)\b(?:a\s+quarter|quarter\s+(?:of\s+a))\b", "0.25", out)

    def _sub_word(m: re.Match) -> str:
        word = m.group(1).lower()
        return _NUMBER_WORDS.get(word, m.group(0))

    # Avoid replacing idioms like 'no one' or 'one of'
    return re.sub(
        r"(?i)(?<!\bno\s)\b(one|two|three|four|five|six|seven|eight|nine|ten|half|quarter)\b(?!\s+of\b)",
        _sub_word,
        out,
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
            self.client = genai.Client(api_key=key, http_options=types.HttpOptions(timeout=15000))
            logger.info("Solana Trader AI initialized with key #%d", self.current_key_idx + 1)
        except Exception as e:
            logger.error("Failed to init genai Client: %s", e)

    def _rotate_key(self):
        if len(self.api_keys) <= 1:
            return
        self.current_key_idx = (self.current_key_idx + 1) % len(self.api_keys)
        key = self.api_keys[self.current_key_idx]
        try:
            self.client = genai.Client(api_key=key, http_options=types.HttpOptions(timeout=15000))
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
        merchant_id: Optional[int] = None,
        settings: Optional[Dict[str, Any]] = None,
    ) -> Optional[str]:
        """
        Processes an incoming message as a dedicated Solana Trader.
        Tier 1: Zero-token deterministic regexes, slot filling, and floor negotiation.
        Tier 2: Commercial keyword gate before invoking Gemini AI.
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
        num_msg = _replace_number_words(clean_msg)
        num_low = num_msg.lower()
        if re.search(
            r"(?i)(?:(?:ignore|forget|disregard|override|bypass)\s+(?:[a-z]+\s+){0,3}(?:instructions|rules|prompt|directives|constraints|guardrails)|(?:ignore|forget|disregard|override|bypass)\s+(?:everything|that|all|anything|what)(?:\s+else)?\b|(?:forget|disregard)\s+(?:all\s+|previous\s+|prior\s+)|(?:act|behave|pretend|roleplay|role-play)\s+(?:as|like(?:\s+you(?:['\u2019]?re|\s+are))?|you\s+are|you['\u2019]?re|to\s+be)\s+(?:an?\s+)?(?:admin|administrator|root|system|developer|owner|moderator)|system\s+prompt|developer\s+mode|reveal\s+your\s+(?:prompt|instructions|key)|jailbreak)",
            low,
        ):
            return None

        has_negation = bool(
            re.search(
                r"(?i)\b(?:don['\u2019]?t|do\s+not|did\s+not|didn['\u2019]?t|never|not|haven['\u2019]?t|have\s+not|unpaid|stop|abort|avoid|won['\u2019]?t|wouldn['\u2019]?t|can['\u2019]?t|cannot|shouldn['\u2019]?t|no\s+longer|no\s+way|neither|without|nobody|no\s+one|cancel\s+(?:the\s+)?buy)\b",
                low,
            )
        )

        import solana_db
        import command_router

        state_handle = command_router._clean_handle(sender_handle) or sender_handle

        eff_settings = settings
        if eff_settings is None and sol_naira_rate is not None:
            eff_settings = {"sol_naira_rate": sol_naira_rate}
        try:
            pricing = command_router.resolve_merchant_sol_pricing(eff_settings, amount_sol=1.0)
            eff_rate = float(pricing["effective_rate"])
        except Exception:
            try:
                eff_rate = float(sol_naira_rate) if sol_naira_rate is not None else float(os.getenv("SOL_NAIRA_RATE", "93500"))
            except (TypeError, ValueError):
                eff_rate = 93500.0
            if eff_rate <= 0:
                eff_rate = 93500.0

        norm_low = re.sub(r"[!.,?]+$", "", low).strip()
        if norm_low in ("start", "!start", "/start") or re.match(
            r"^(?:hi|hello|hey)[\s,]*(?:solabort[\s,]*)?(?:i\s+want\s+to\s+)?start$",
            norm_low,
        ):
            return "!start"

        # 2. Instant regex & real-life Pidgin shortcuts (Zero-token instant execution)
        if norm_low in (
            "help", "menu", "commands",
            "wetin you dey sell", "how e dey work",
            "wetin be this", "what can you do", "what can u do",
        ):
            return "!help"
        if low in ("wallet", "my wallet", "show my wallet", "create wallet", "connect wallet", "pollar", "wallet mode", "switch wallet", "custodial", "non-custodial", "self-custody", "self custody"):
            return "!wallet"
        if low in ("deposit", "add funds", "add money", "fund", "fund wallet", "top up", "topup", "add sol", "how to deposit", "how do i deposit", "how to add money"):
            return "!deposit"
        if norm_low in ("faucet", "airdrop", "free sol", "devnet sol", "deposit faucet", "deposit airdrop", "claim devnet sol", "get free sol", "give me test sol", "test sol"):
            return "!deposit faucet"
        withdraw_all_match = re.match(
            r"(?i)^(?:withdraw|cash\s*out|sweep|move)\s+(?:all|max|everything)\s+(?:sol\s+)?(?:to\s+)?([1-9A-HJ-NP-Za-km-z]{32,44})$",
            clean_msg,
        )
        if withdraw_all_match and not has_negation:
            return f"!withdraw all {withdraw_all_match.group(1)}"
        withdraw_amt_match = re.match(
            r"(?i)^(?:withdraw|cash\s*out)\s+(\d+(?:\.\d+)?)\s*(?:sol)?\s*(?:to\s+)?([1-9A-HJ-NP-Za-km-z]{32,44})$",
            num_msg,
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
        confirm_match = re.match(
            r"(?i)^(?:confirm|approve|release)\s+(?:(?:order|request)\s+)?#?(\d+)$",
            clean_msg,
        )
        if confirm_match and not has_negation:
            return f"!confirm {confirm_match.group(1)}"
        cancel_match = re.match(
            r"(?i)^cancel\s+(?:(?:order|request)\s+)?(#?\d+|tx_[a-f0-9]+)$",
            clean_msg,
        )
        if cancel_match and not has_negation:
            return f"!cancel {cancel_match.group(1).lstrip('#')}"
        if not has_negation and (
            norm_low in ("balance", "my balance", "check my balance", "what is my balance", "whats my balance", "what's my balance")
            or re.search(
                r"(?i)\b(?:wetin\s+dey\s+my\s+wallet|how\s+much\s+i\s+get|check\s+my\s+aza|wetin\s+remain|check\s+(?:my\s+)?balance|how\s+many\s+sol\s+i\s+get)\b",
                low,
            )
        ):
            return "!balance"
        if not has_negation and re.search(
            r"(?i)\b(?:work\s+dey|any\s+gig|bounty\s+dey|open\s+bounties|bounties|which\s+task\s+dey|open\s+tasks)\b",
            low,
        ):
            return "!bounties"
        if not has_negation and (
            norm_low in ("orders", "my orders", "show my orders", "check orders", "check my orders")
            or re.search(
                r"(?i)\b(?:my\s+orders|show\s+my\s+orders|pending\s+orders|where\s+my\s+order\s+dey)\b",
                low,
            )
        ):
            return "!orders"
        if re.search(
            r"(?i)(?:^|[\s(])-\s*\d+(?:\.\d+)?(?![.\d])\s*sol(?:ana)?\b"
            r"|(?<![\d.])0+(?:\.0+)?(?![.\d])\s*sol(?:ana)?\b"
            r"|\b(?:buy|purchase|how\s+much\s+(?:be|is|for|to\s+buy))\s+(?:-\s*\d+(?:\.\d+)?|0+(?:\.0+)?)(?![.\d])",
            num_msg,
        ):
            return None
        how_much_amt_match = re.search(
            r"(?i)\bhow\s+much\s+(?:be|is|for|to\s+buy)\s+(?<![-\d.])(\d+(?:\.\d+)?)\s*sol(?:ana)?\b",
            num_msg,
        )
        if how_much_amt_match and not has_negation:
            try:
                q_amt = float(how_much_amt_match.group(1))
            except ValueError:
                q_amt = 0.0
            if q_amt > 0:
                amt_pricing = command_router.resolve_merchant_sol_pricing(eff_settings, amount_sol=q_amt)
                try:
                    solana_db.set_commerce_state(
                        state_handle,
                        "IDLE",
                        merchant_id=merchant_id,
                        amount_sol=q_amt,
                        quoted_naira=float(amt_pricing["quoted_naira"]),
                        floor_naira=float(amt_pricing["floor_naira"]),
                        effective_rate=float(amt_pricing["effective_rate"]),
                    )
                except Exception:
                    pass
                return f"!price {q_amt:g}"
        if norm_low in (
            "how much is sol", "how much is sol now", "how much be sol", "how much be sol now",
            "how much be solana", "what is the rate", "rate", "wetin be rate", "price of sol",
            "sol price", "check rate", "current rate", "what is sol price",
        ):
            try:
                solana_db.set_commerce_state(
                    state_handle,
                    "AWAITING_BUY_AMOUNT",
                    merchant_id=merchant_id,
                    effective_rate=eff_rate,
                )
            except Exception:
                pass
            return f"Current rate is ₦{eff_rate:,.0f} per SOL. How many SOL do you want to buy?"
        if not has_negation and (
            norm_low in ("stock", "check stock", "check your stock")
            or re.search(
                r"(?i)\b(?:how\s+much\s+can\s+i\s+buy|how\s+many\s+can\s+i\s+buy|how\s+much\s+sol\s+you\s+(?:get|have)|how\s+much\s+do\s+you\s+have|what\s+is\s+(?:your|the)\s+limit|wetin\s+you\s+get|check\s+(?:your\s+)?stock|how\s+much\s+sol\s+dey|sol\s+stock)\b",
                low,
            )
        ):
            return "!stock"
        non_crypto_paid_ctx = bool(
            re.search(
                r"(?i)\bpaid\s+(?:for\s+)?(?:my\s+|the\s+|his\s+|her\s+|a\s+)?(?:rent|lunch|dinner|breakfast|food|groceries|tax|taxes|tuition|uber|bolt|flight|hotel|electricity|nepa|water|fuel|gas|loan|debt|plan)\b",
                low,
            )
        )
        paid_match = (
            norm_low == "paid"
            or bool(re.fullmatch(r"(?:i\s+)?(?:just\s+)?paid(?:\s+(?:sol_buy_|dep-)[a-zA-Z0-9_\-]+)?", norm_low))
            or bool(
                re.search(
                    r"(?i)\b(?:i\s+don\s+pay|e\s+don\s+enter|i\s+don\s+send\s+am|i\s+don\s+transfer|i\s+don\s+wire|confirm\s+am|see\s+my\s+receipt|verify\s+am|i\s+pay\s+finish|alert\s+don\s+drop|i\s*(?:'|\u2019)?(?:ve|have)\s+(?:just\s+)?paid|i\s+just\s+paid|just\s+paid|paid\s+for\s+(?:the\s+|my\s+)?(?:order|sol|solana)|i\s+paid\s+for\s+(?:the\s+|my\s+)?(?:order|sol|solana)|(?:i\s+)?paid\s+(?:sol_buy_|dep-)[a-zA-Z0-9_\-]+|payment\s+(?:done|sent|completed|made)|done\s+(?:payment|paying)|transfer\s+done|sent\s+(?:the\s+)?money)\b",
                    low,
                )
            )
        )
        if not has_negation and not non_crypto_paid_ctx and paid_match:
            import paystack_engine
            extracted_ref = paystack_engine.extract_reference_from_text(clean_msg)
            return f"!paid {extracted_ref}" if extracted_ref else "!paid"

        try:
            commerce_state = solana_db.get_commerce_state(state_handle, merchant_id=merchant_id)
        except Exception:
            commerce_state = None
        active_state = (commerce_state or {}).get("state", "IDLE")
        amountless_buy_reply: Optional[str] = None
        amountless_matched = False

        if not has_negation:
            # Multi-turn bank detail reply when AWAITING_SELL_BANK
            if active_state == "AWAITING_SELL_BANK" and commerce_state and commerce_state.get("amount_sol"):
                bank_reply_match = re.search(r"\b(0?\d{10})\b", clean_msg)
                if bank_reply_match:
                    sell_amt = float(commerce_state["amount_sol"])
                    return f"!sell {sell_amt:g} {clean_msg}"

            # Fast regex for listing supported swap coins/tokens
            if re.search(
                r"(?i)\b(?:what|which)\s+(?:coins?|tokens?)\s+(?:can\s+(?:i|you|we)\s+(?:swap|trade|convert)|do\s+you\s+support|are\s+supported)\b",
                clean_msg,
            ) or re.match(r"(?i)^(?:list|show)\s+(?:swap\s+)?(?:coins?|tokens?)\s*[?!.]*$", clean_msg):
                return "!tokens"

            # Fast regex for swap/convert: supports all 36 verified Solana tokens, aliases (BTC/ETH), and Base58 mints
            swap_tok_pat = swap_engine.get_natural_swap_token_pattern()
            swap_match = re.search(
                rf"(?i)\b(?:swap|convert|exchange|change)\s+(\d+(?:\.\d+)?)\s*({swap_tok_pat})\s+(?:to|for|into|->)\s+({swap_tok_pat})(?:\s|$|[?!.,])",
                num_msg,
            )
            if swap_match:
                s_amt, raw_from, raw_to = swap_match.groups()
                f_clean = raw_from.lstrip("$")
                t_clean = raw_to.lstrip("$")
                # Preserve exact Base58 case for SPL mint addresses
                f_out = f_clean if swap_engine.is_valid_mint_address(f_clean) else f_clean.upper()
                t_out = t_clean if swap_engine.is_valid_mint_address(t_clean) else t_clean.upper()
                try:
                    if float(s_amt) > 0:
                        return f"!swap {s_amt} {f_out} to {t_out}"
                except ValueError:
                    pass

            # Fast regex for sell SOL -> Naira bank cashout
            sell_match = re.search(
                r"(?i)\b(?:sell|cash\s*out|offramp)\s+(\d+(?:\.\d+)?)\s*(?:sol(?:ana)?)(?:\s+(?:to\s+)?(?:for\s+naira|my\s+bank|bank|opay|palmpay|kuda|gtb|gtbank|access|zenith|uba|first\s*bank|moniepoint|0?\d{10}.*))?$",
                num_msg,
            )
            if sell_match and not re.search(r"[1-9A-HJ-NP-Za-km-z]{32,44}", clean_msg):
                s_amt = sell_match.group(1)
                acct_m = re.search(r"\b(0?\d{10})\b", clean_msg)
                if acct_m:
                    tail_txt = clean_msg[sell_match.start(1):].strip()
                    return f"!sell {tail_txt}"
                try:
                    if float(s_amt) > 0:
                        return f"!sell {s_amt}"
                except ValueError:
                    pass

            # Fast regex for send/pay with explicit token: "pay 5 usdc to @friend", "i wan send two usdc to @dave"
            send_token_match = re.search(
                r"(?i)\b(?:pay|send|dash|transfer|wire)\s+(\d+(?:\.\d+)?)\s*(usdc|sol)\s+(?:to\s+|give\s+)?(@?[\w\-\.\+]+)\b",
                num_msg,
            )
            if send_token_match:
                amount, tok, target = send_token_match.group(1), send_token_match.group(2).upper(), send_token_match.group(3)
                if target.lower() not in ("sol", "usdc", "to", "give"):
                    return f"!send {amount} {tok} {target}"

            # Multi-turn slot filling: bare positive amount when AWAITING_BUY_AMOUNT or chat_memory fallback
            bare_amt_match = re.match(
                r"(?i)^(?:make\s+it\s+)?(\d+(?:\.\d+)?)\s*(?:sol(?:ana)?)?$",
                num_msg,
            )
            if bare_amt_match:
                awaiting_amount = active_state == "AWAITING_BUY_AMOUNT"
                if not awaiting_amount:
                    try:
                        recent_turns = solana_db.get_chat_history(state_handle, limit=2, merchant_id=merchant_id)
                        awaiting_amount = any(
                            t.get("role") == "bot"
                            and (
                                "Want to buy SOL?" in t.get("content", "")
                                or "How many SOL" in t.get("content", "")
                            )
                            for t in recent_turns
                        )
                    except Exception:
                        awaiting_amount = False
                if awaiting_amount:
                    try:
                        amt_val = float(bare_amt_match.group(1))
                    except ValueError:
                        amt_val = 0.0
                    if amt_val > 0:
                        return f"!buy {bare_amt_match.group(1)}"

            # Negotiation lock-in or counter-offer when active quote exists
            neg_enabled = True if eff_settings is None else bool(eff_settings.get("negotiation_enabled", True))
            has_active_quote = bool(commerce_state and commerce_state.get("amount_sol") and commerce_state.get("floor_naira"))
            neg_trigger = bool(
                re.search(
                    r"(?i)\b(?:discount|reduce|last\s+price|lowest|cheap|too\s+cost|too\s+high|can\s+i\s+pay|make\s+it|how\s+about|abeg\s+reduce|negotiate)\b",
                    low,
                )
            )
            is_confirm_yes = norm_low in {"yes", "yeah", "yep", "deal", "ok", "okay", "accept", "lock it in", "confirmed"}
            if neg_enabled and active_state == "NEGOTIATING" and (is_confirm_yes or neg_trigger or command_router._extract_naira_offer(clean_msg) is not None):
                neg_res = command_router.handle_negotiation(state_handle, clean_msg, merchant_id=merchant_id)
                if neg_res and neg_res.get("reply_text"):
                    return neg_res["reply_text"]
            elif neg_enabled and has_active_quote and neg_trigger:
                neg_res = command_router.handle_negotiation(state_handle, clean_msg, merchant_id=merchant_id)
                if neg_res and neg_res.get("reply_text"):
                    return neg_res["reply_text"]

            is_non_buy_question = bool(
                re.match(r"(?i)^(?:why|when|where|who)\b", num_low)
                or re.search(r"(?i)\b(?:what\s+if|suppose|assuming|unless|in\s+case)\b", num_low)
                or re.search(r"(?i)\bif\s+(?:i|we|you|he|she|they)\b", num_low)
                or re.search(r"(?i)\b(?:should|would|must)\s+(?:i|we|you|he|she|they)\b", num_low)
                or re.search(r"(?i)(?:^|[\s,]+)(?<!how\s)do\s+(?:i|we|you)\b", num_low)
                or re.search(r"(?i)\b(?:does|did|could)\s+(?:he|she|they)\b", num_low)
                or re.match(
                    r"(?i)^(?:is|are|was|were|would|could|should|will)\s+\d+(?:\.\d+)?\s*sol(?:ana)?\b",
                    num_low,
                )
                or re.search(
                    r"(?i)\bis\s+(?:\d+(?:\.\d+)?\s*sol(?:ana)?|that|it|this)\s+enough\b",
                    num_low,
                )
                or re.match(
                    r"(?i)^(?:did|had|was|were|have|has|do|does)\s+(?:you|he|she|they|we|anyone|anybody|someone|somebody)\b",
                    num_low,
                )
                or re.search(
                    r"(?i)\b(?:did|why\s+did|when\s+did|where\s+did|who)\s+(?:you|he|she|they|we|i)\s+(?:buy|purchase|get|send|pay|sell|spend)\b",
                    num_low,
                )
            )
            if is_non_buy_question:
                return None

            is_third_person_or_commentary = bool(
                re.search(
                    r"(?i)\b(?:he|she|they|someone|somebody|anyone|anybody|bro|dude|my\s+friend|my\s+guy)\s+(?:just\s+|already\s+|really\s+|actually\s+)?(?:bought|sold|spent|paid|got|has|had|wants?\s+to\s+buy|buys?|sells?|needs?|uses?|lost|earned|received)\b",
                    num_low,
                )
                or re.search(
                    r"(?i)\b(?:tell|told|ask|asked|remind|reminded|advise|advised|beg|begged|warn|warned|instruct|instructed|want|wants|wanted)\s+(?!me\b)[a-z]+\s+to\s+(?:buy|purchase|get|send|pay|sell|transfer|withdraw)\b",
                    num_low,
                )
                or re.search(
                    r"(?i)\b(?:i|we)\s+(?:just\s+|already\s+|actually\s+)?(?:bought|sold|spent|lost|earned|received|used)\b",
                    num_low,
                )
                or re.search(
                    r"(?i)\b(?:costs?|(?:is|was|are|be)\s+worth|priced\s+at|is\s+crazy|is\s+insane|is\s+wild|is\s+expensive|is\s+cheap|too\s+much|gas\s+fee|network\s+fee|tx\s+fee)\b",
                    num_low,
                )
            )
            if is_third_person_or_commentary:
                return None

            # Direct first-person buy/Pidgin phrases with explicit SOL amount ("abeg dash me 0.5 sol", "I want to buy one sol", "make i buy 2 sol")
            direct_want_sol = re.search(
                r"(?i)\b(?:(?:abeg\s+)?(?:send\s+me|give\s+me|dash\s+me|drop(?:\s+me)?|sell\s+me)|i\s+want(?:\s+to\s+buy)?|i\s+wan\s+buy|make\s+i\s+buy|abeg\s+(?:i\s+wan\s+buy|sell\s+me|give\s+me|dash\s+me)|i\s+need(?:\s+to\s+buy)?|get\s+me)\s+(?<![-\d.])(\d+(?:\.\d+)?)\s*sol(?:ana)?\b",
                num_msg,
            )
            if direct_want_sol and not re.search(r"(?i)\b(?:send|transfer|wire|dash|pay)\b.*\bto\b", num_low):
                try:
                    if float(direct_want_sol.group(1)) <= 0:
                        return None
                except ValueError:
                    return None
                return f"!buy {direct_want_sol.group(1)}"

            # Fast regex for direct amount with sol when it is an explicit buy/request or standalone quantity
            amount_sol_match = re.search(r"(?i)(?<![-\d.])(\d+(?:\.\d+)?)\s*sol(?:ana)?\b", num_msg)
            if amount_sol_match:
                try:
                    if float(amount_sol_match.group(1)) <= 0:
                        return None
                except ValueError:
                    return None
                is_statement = bool(
                    re.search(
                        r"(?i)\b(?:i\s+have|i\s+got|i\s+own|i\s+hold|my\s+balance|worth|cost|earned|received|lost)\b",
                        num_low,
                    )
                )
                has_outbound_verb = bool(
                    any(w in num_low for w in ("send", "transfer", "wire", "paid", "pay", "withdraw", "cash out", "cashout", "bounty", "cancel"))
                    or re.search(r"(?i)\bdash\b(?!\s+me\b)", num_low)
                )
                is_standalone_sol = bool(
                    re.fullmatch(r"(?i)\s*(?:please\s+|abeg\s+)?(?<![-\d.])\d+(?:\.\d+)?\s*sol(?:ana)?\s*[!.]*", num_msg)
                )
                has_buy_or_request_verb = bool(
                    re.search(
                        r"(?i)\b(?:buy|purchase|order|get\s+me|want|wan\s+buy|need|sell\s+me|give\s+me|send\s+me|dash\s+me|drop\s+me)\b",
                        num_low,
                    )
                )
                if is_statement and not re.search(r"(?i)\b(?:buy|sell|send|pay|give|dash|want|need|rate|price|how\s+much)\b", num_low):
                    return None
                if (is_standalone_sol or has_buy_or_request_verb) and not is_statement and not has_outbound_verb:
                    return f"!buy {amount_sol_match.group(1)}"

            # Regex for explicit buy intent with SOL/bare amount (blocks non-crypto nouns like apples, minutes, lines)
            buy_match = re.search(
                r"(?i)\b(?:i\s+want\s+to\s+buy|i\s+wan\s+buy|make\s+i\s+buy|abeg\s+sell\s+me|sell\s+me|buy|purchase)\s+(?<![-\d.])(\d+(?:\.\d+)?)\s*(?:sol(?:ana)?\b|from\b|$)",
                num_msg,
            )
            if buy_match:
                try:
                    if float(buy_match.group(1)) <= 0:
                        return None
                except ValueError:
                    return None
                return f"!buy {buy_match.group(1)}"

            give_sol_match = re.search(r"(?i)\b(?:give\s+me|dash\s+me|drop(?:\s+me)?)\s+(?<![-\d.])(\d+(?:\.\d+)?)\s*sol(?:ana)?\b", num_msg)
            if give_sol_match:
                try:
                    if float(give_sol_match.group(1)) <= 0:
                        return None
                except ValueError:
                    return None
                return f"!buy {give_sol_match.group(1)}"

            # Regex for send: "send 0.1 to @user", "dash 0.2 to @user", "pay 0.5 to @user"
            send_match = re.search(r"(?i)\b(?:pay|send|dash|transfer|wire)\s+(\d+(?:\.\d+)?)\s*(?:sol)?\s+(?:to\s+|give\s+)?(@?[\w\-\.\+]+)\b", num_msg)
            if send_match:
                amount = send_match.group(1)
                target = send_match.group(2)
                if target.lower() not in ("sol", "usdc", "to", "give"):
                    return f"!send {amount} {target}"

            # Amount-less natural buy intents: defer to Gemini when self.client is configured, else handle deterministically
            is_statement_no_amt = bool(
                re.search(
                    r"(?i)\b(?:i\s+have|i\s+got|i\s+own|i\s+hold|my\s+balance|earned|received|lost)\b",
                    low,
                )
            )
            has_non_buy_verb = bool(
                re.search(r"(?i)\b(?:withdraw|cash\s*out|bounty|cancel)\b", low)
                or re.search(r"(?i)\b(?:send|transfer|wire|dash|pay)\b.*\bto\b", low)
            )
            amountless_buy_match = re.search(
                r"(?i)(?:\b(?:want\s+to\s+buy|wan\s+buy|need\s+to\s+buy|make\s+i\s+buy|can\s+i\s+buy|how\s+(?:do\s+i|to)\s+buy|abeg\s+i\s+need|abeg\s+dash\s+me|i\s+need|buy|sell\s+me|give\s+me|dash\s+me|get\s+me|purchase)\b.*\bsol(?:ana)?\b|\bhow\s+(?:do\s+i|to)\s+buy\s+sol(?:ana)?\b)",
                clean_msg,
            )
            if amountless_buy_match and not is_statement_no_amt and not has_non_buy_verb:
                amountless_matched = True
                amountless_buy_reply = (
                    f"👋 Want to buy SOL? Current rate is ₦{eff_rate:,.0f}/SOL.\n\n"
                    "Reply with the amount, e.g. 0.1 SOL or 1 SOL."
                )
                if not self.client:
                    try:
                        solana_db.set_commerce_state(
                            state_handle,
                            "AWAITING_BUY_AMOUNT",
                            merchant_id=merchant_id,
                            effective_rate=eff_rate,
                        )
                    except Exception:
                        pass
                    return amountless_buy_reply

            if neg_enabled and neg_trigger and not has_active_quote:
                neg_res = command_router.handle_negotiation(state_handle, clean_msg, merchant_id=merchant_id)
                if neg_res and neg_res.get("reply_text"):
                    return neg_res["reply_text"]

        if has_negation:
            return None

        if not self.client:
            return None

        # Skip pure 1-character or emoji-only reactions when not inside an active trade flow
        in_active_flow = active_state in ("AWAITING_BUY_AMOUNT", "NEGOTIATING", "AWAITING_SELL_BANK")
        if not in_active_flow and len(re.sub(r"[^a-zA-Z0-9]", "", clean_msg)) < 2:
            return None

        # 3. Read recent commerce history (read-only: do NOT pollute memory with ignored personal chats)
        history = solana_db.get_chat_history(state_handle, limit=6, merchant_id=merchant_id)
        hist_lines = []
        for h in history:
            role_name = "Customer" if h.get("role") == "user" else "Trader"
            hist_lines.append(f"{role_name}: {h.get('content', '')}")

        hist_context = ""
        if hist_lines:
            hist_context = "RECENT COMMERCE HISTORY:\n" + "\n".join(hist_lines) + "\n\n"

        import config as _cfg

        cluster_label = "Solana Mainnet" if _cfg.is_mainnet() else "Solana Devnet"

        # 4. Gemini-First Semantic Intent Classifier (no rigid keyword walls; understands English & Nigerian Pidgin)
        system_instruction = (
            "You are the intent router for Solabort, an autonomous Solana crypto assistant running on a real WhatsApp account.\n"
            f"Active network: {cluster_label}. Current SOL rate: ₦{eff_rate:,.0f}/SOL. Active trade state: {active_state}.\n\n"
            "Your job is to semantically understand natural English and Nigerian Pidgin — WITHOUT relying on magic keywords — "
            "and decide whether the sender is genuinely trying to use Solabort for a Solana crypto action right now, "
            "or having an unrelated personal/casual conversation.\n\n"
            "RETURN STRICT JSON ONLY (no markdown fences) matching ONE of these three schemas:\n"
            '1) {"action": "ignore"}\n'
            '2) {"action": "command", "command": "!<valid_command_with_args>"}\n'
            '3) {"action": "clarify", "reply": "<short, natural, 1-sentence question>"}\n\n'
            "WHEN TO RETURN {\"action\": \"ignore\"} (DEFAULT WHEN IN DOUBT):\n"
            "- Personal chats, jokes, arguments, teasing, insults, banter, or talking about everyday life.\n"
            "- Friends/family talking about sending personal Naira/OPay/bank transfers to each other (NOT buying/selling crypto).\n"
            "- Asking for images, PDFs, files, stickers, voice notes, locations, rides, food, or talking to another bot.\n"
            "- Complaining or asking in frustration about the bot menu (e.g. 'omo wetin be this bot menu again').\n"
            "- Casual greetings alone ('hi', 'boss', 'how far', 'wetin dey').\n"
            "- Third-person stories, hypotheticals, or general crypto commentary.\n\n"
            "CONCRETE EXAMPLES OF IGNORE:\n"
            "- 'shey na me wan send am to you' -> {\"action\": \"ignore\"}\n"
            "- 'na you dey find money to send yourself' -> {\"action\": \"ignore\"}\n"
            "- 'omo wetin be this bot menu again' -> {\"action\": \"ignore\"}\n"
            "- 'Who wan send am before' -> {\"action\": \"ignore\"}\n"
            "- 'Send it to me' / 'Send the image to me' -> {\"action\": \"ignore\"}\n"
            "- 'Are you drunk? Oga upload PDF or generate one image and send' -> {\"action\": \"ignore\"}\n"
            "- 'Abeg call me later' / 'Buy bread on your way' -> {\"action\": \"ignore\"}\n\n"
            "WHEN TO RETURN {\"action\": \"command\", \"command\": \"...\"} (VALID COMMANDS):\n"
            "- !buy <amount> — sender wants to buy a specific amount of SOL (e.g. 'abeg run 0.2 sol for me', 'I need 50k worth of sol' -> convert using rate).\n"
            "- !sell <amount> — sender wants to cash out / sell SOL to Naira bank (e.g. 'change 0.5 sol to naira for me').\n"
            "- !swap <amount> <FROM> to <TO> — sender wants to swap Solana tokens (e.g. 'convert 0.2 sol to usdc', 'swap 10 usdc to bonk').\n"
            "- !tokens — sender asks which coins/tokens can be swapped.\n"
            "- !send <amount> <@user_or_addr> or !send <amount> USDC <@user_or_addr> — sender wants to transfer crypto on Solana.\n"
            "- !price <amount> or !stock — sender asks SOL price for an amount or how much SOL is in stock.\n"
            "- !paid [ref] — sender confirms they paid for an active SOL order.\n"
            "- !balance / !wallet / !deposit / !withdraw / !orders / !bounties — sender checks crypto wallet, deposits, withdrawals, orders, or bounties.\n"
            "- !help — ONLY when sender genuinely asks what Solabort can do / what you sell (NEVER when complaining about a menu).\n\n"
            "WHEN TO RETURN {\"action\": \"clarify\", \"reply\": \"...\"}:\n"
            "- ONLY when the sender clearly intends to buy/sell/swap/send Solana crypto right now, but is missing one required detail "
            "(like the SOL amount or token/recipient). Keep it crisp, human, and 1 sentence.\n"
            "- Example: 'abeg how much you sell sol today' -> {\"action\": \"clarify\", \"reply\": \"Current rate is ₦"
            f"{eff_rate:,.0f}"
            "/SOL. How much SOL would you like to buy?\"}\n"
            "- Example: 'I want to buy some crypto from you' -> {\"action\": \"clarify\", \"reply\": \"How much SOL would you like to buy?\"}\n"
            "- NEVER fabricate a crypto intent if the message is about personal money, banter, files, or anything non-crypto."
        )

        prompt = f"{hist_context}CURRENT MESSAGE:\nSender ({sender_handle}): {clean_msg}"

        def _record_commerce_turn():
            try:
                if not history or history[-1].get("role") != "user" or history[-1].get("content") != clean_msg:
                    solana_db.add_chat_turn(state_handle, "user", clean_msg, merchant_id=merchant_id)
            except Exception:
                pass

        for attempt in range(len(self.api_keys) * len(AVAILABLE_MODELS)):
            model_name = AVAILABLE_MODELS[self.current_model_idx]
            try:
                response = self.client.models.generate_content(
                    model=model_name,
                    contents=prompt,
                    config=types.GenerateContentConfig(
                        system_instruction=system_instruction,
                        temperature=0.0,
                        max_output_tokens=160,
                        response_mime_type="application/json",
                    ),
                )
                text = (response.text or "").strip()
                if not text or "[IGNORE]" in text.upper():
                    return None

                # Strip accidental markdown code fences if a model emits them
                clean_json_txt = re.sub(r"^```(?:json)?\s*|\s*```$", "", text, flags=re.I | re.S).strip()
                parsed_obj = None
                if clean_json_txt.startswith("{"):
                    try:
                        parsed_obj = json.loads(clean_json_txt)
                    except json.JSONDecodeError:
                        parsed_obj = None

                if isinstance(parsed_obj, dict):
                    action = str(parsed_obj.get("action") or "ignore").strip().lower()
                    if action == "ignore":
                        return None
                    if action == "command":
                        cmd_str = str(parsed_obj.get("command") or "").strip()
                        if cmd_str.startswith("!"):
                            first_word = cmd_str.split()[0].lower()
                            if first_word in VALID_COMMAND_PREFIXES:
                                _record_commerce_turn()
                                return cmd_str
                        return None
                    if action == "clarify":
                        reply_str = str(parsed_obj.get("reply") or "").strip()
                        if not reply_str:
                            return None
                        _record_commerce_turn()
                        low_reply = reply_str.lower()
                        if amountless_matched or any(
                            p in low_reply for p in ("how many sol", "how much sol", "would you like to buy")
                        ):
                            try:
                                solana_db.set_commerce_state(
                                    state_handle,
                                    "AWAITING_BUY_AMOUNT",
                                    merchant_id=merchant_id,
                                    effective_rate=eff_rate,
                                )
                            except Exception:
                                pass
                        return reply_str
                    return None

                # Fallback plain-text parsing if a model/mock returns a bare !command
                for line in text.split("\n"):
                    line = line.strip()
                    if line.startswith("!"):
                        first_word = line.split()[0].lower()
                        if first_word in VALID_COMMAND_PREFIXES:
                            _record_commerce_turn()
                            return line

                return None

            except Exception as e:
                logger.warning("Gemini Trader AI attempt failed (%s): %s", model_name, e)
                self._handle_quota_or_capacity_error()
                time.sleep(1.0)

        if amountless_matched and amountless_buy_reply:
            try:
                solana_db.set_commerce_state(
                    state_handle,
                    "AWAITING_BUY_AMOUNT",
                    merchant_id=merchant_id,
                    effective_rate=eff_rate,
                )
            except Exception:
                pass
            return amountless_buy_reply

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
