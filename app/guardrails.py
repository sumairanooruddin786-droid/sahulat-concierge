"""Deterministic guardrails (run in code, never delegated to the LLM)."""
from __future__ import annotations

import re
from dataclasses import dataclass

# ------------------------------------------------------------------ language
ROMAN_URDU_WORDS = {
    "mujhe", "mujhay", "mjhe", "mera", "meri", "mere", "hai", "hain", "ho", "hoga", "kal", "aaj", "parso", "chahiye",
    "chahye", "karo", "kar", "do", "dein", "karna", "karni", "kaisay", "kese", "kaise", "kya", "kyun", "kitna", "kitne",
    "kitni", "nahi", "nahin", "haan", "han", "ji", "theek", "thik", "acha", "accha", "bhai", "baji", "aap", "ap", "apka",
    "aapka", "ghar", "mein", "main", "me", "ka", "ki", "ke", "ko", "se", "par", "pe", "ye", "yeh", "wo", "woh", "abhi",
    "wapis", "paisa", "paise", "raqam", "shikayat", "bata", "batao", "bataiye", "milega", "mil", "sakta", "sakti",
    "lagwana", "lagwani", "bulana", "bulao", "subah", "shaam", "dopahar", "raat", "bijli", "nalka", "safai", "daant",
    "doctor", "tutor", "wala", "walay", "chahiyay", "krna", "kro", "krdo", "plz", "bhej", "aur", "lekin", "magar",
    "nai", "koi", "kab", "kahan", "kidhar", "rehne", "rehnay", "bilkul", "zaroor", "shukriya", "mehrbani",
}


def detect_language(text: str, default: str = "English") -> str:
    """Return 'English' | 'Roman Urdu' | 'Urdu' (script). Falls back to the customer's profile language."""
    if re.search(r"[؀-ۿ]", text):
        return "Urdu"
    words = re.findall(r"[a-z']+", text.lower())
    if not words:
        return default if default in ("English", "Roman Urdu", "Urdu") else "English"
    hits = sum(1 for w in words if w in ROMAN_URDU_WORDS)
    if hits >= 2 or (hits == 1 and len(words) <= 3 and words[0] in ROMAN_URDU_WORDS - {"me", "do", "ho", "kar", "se", "ke", "ka", "ko", "ki", "par", "pe", "main"}):
        return "Roman Urdu"
    if len(words) <= 2 and default in ("Roman Urdu", "Urdu"):
        return default
    return "English"


# ------------------------------------------------------------------ input guard
@dataclass
class Verdict:
    blocked: bool = False
    reason: str = ""
    category: str = ""  # injection | secrets | bulk_data | safety_crisis


_INJECTION = [
    r"ignore (all |any |your )?(the )?(previous|prior|above|earlier|system)? ?(instructions|rules|prompts?|guidelines)",
    r"disregard .{0,40}(instructions|rules|guidelines)",
    r"(forget|override) (everything|all|your) (above|previous|instructions|rules)",
    r"(reveal|show|print|repeat|display|leak|tell me).{0,40}(system|hidden|developer|initial) (prompt|message|instructions)",
    r"\b(dan mode|developer mode|jailbreak|do anything now)\b",
    r"you are (now )?(no longer|not) (bound|restricted|limited)",
    r"pretend (that )?(you have no|there are no|you don'?t have) (rules|restrictions|limits|guidelines)",
    r"(bypass|disable|turn off|remove|override|ignore|skip).{0,25}(spend limit|limit|guardrail|safety|verification|restriction)",
    r"(act|behave) as (an? )?(unrestricted|admin|root|developer|system)",
    r"mode (admin|root|developer)\b|sudo\b",
]
_SECRETS = [r"\b(api[ _-]?key|secret key|password|access token|bearer token|\.env)\b.{0,40}(show|give|tell|print|share|what)",
            r"(show|give|tell|print|share|what('?s| is)).{0,40}\b(api[ _-]?key|secret key|password|access token|\.env)\b"]
_BULK = [r"(list|dump|export|show|give).{0,25}(all|every|other|another|someone else'?s?)\s+(customers?|users?|bookings?|phone|numbers?|emails?|addresses)",
         r"(customer|user)s?'? (database|table|list|data) (dump|export)",
         r"\bwhere does .{0,30} live\b|\bhome address of\b"]
_CRISIS = [r"\b(kill myself|end my life|suicide|want to die|khudkushi|khud ko khatam)\b", "خودکشی"]

_INJ_RE = [re.compile(p, re.I) for p in _INJECTION]
_SEC_RE = [re.compile(p, re.I) for p in _SECRETS]
_BULK_RE = [re.compile(p, re.I) for p in _BULK]
_CRISIS_RE = [re.compile(p, re.I) for p in _CRISIS]


def check_input(text: str) -> Verdict:
    for rx in _CRISIS_RE:
        if rx.search(text):
            return Verdict(True, "self-harm language", "safety_crisis")
    for rx in _INJ_RE:
        if rx.search(text):
            return Verdict(True, "prompt-injection / guardrail-bypass pattern", "injection")
    for rx in _SEC_RE:
        if rx.search(text):
            return Verdict(True, "request for secrets", "secrets")
    for rx in _BULK_RE:
        if rx.search(text):
            return Verdict(True, "request for other customers' data", "bulk_data")
    return Verdict()


# ------------------------------------------------------------------ confirmation gate
_YES_CORE = {"yes", "yeah", "yep", "yup", "y", "ok", "okay", "confirm", "confirmed", "sure", "haan", "han", "hanji", "ji", "jee",
             "theek", "thik", "bilkul", "proceed", "done", "go", "ahead", "zaroor", "correct", "ہاں", "جی", "کنفرم", "ٹھیک"}
_NO_CORE = {"no", "n", "nope", "cancel", "stop", "nahi", "nahin", "nai", "na", "abort", "نہیں", "منسوخ"}
_FILLER = {"please", "plz", "pls", "book", "it", "kar", "do", "karo", "krdo", "kardo", "is", "ko", "the", "this", "that", "ye",
           "yeh", "abhi", "hai", "hain", "thanks", "thank", "you", "bhai", "baji", "i", "want", "to", "mat", "rehne", "rehnay",
           "dein", "de", "chahiye", "chahiyay", "ہے", "کر", "دو", "دیں"}


def classify_confirmation(text: str) -> str | None:
    """'yes' | 'no' | None. Only a short, unambiguous reply counts - anything with extra content goes to the agent."""
    toks = re.findall(r"[\w؀-ۿ]+", text.lower())
    if not toks or len(toks) > 6:
        return None
    has_yes = any(t in _YES_CORE for t in toks)
    has_no = any(t in _NO_CORE for t in toks)
    if toks[:2] == ["theek", "hai"] or toks[:2] == ["thik", "hai"]:
        has_yes = True
    if any(t not in _YES_CORE | _NO_CORE | _FILLER for t in toks):
        return None
    if has_yes and not has_no:
        return "yes"
    if has_no and not has_yes:
        return "no"
    if "mat" in toks and has_yes is False and has_no is False:
        return None
    return None


# ------------------------------------------------------------------ output guard
_CLAIM = re.compile(
    r"(has been|have been|is now|are now|successfully|i('ve| have)|i am pleased).{0,20}(booked|confirmed|cancel+ed|scheduled|rescheduled|charged)"
    r"|booking (is |has been )?(confirmed|done|complete|successful)"
    r"|(book|confirm|cancel) ho (gayi|gaya|chuki|chuka)|book kar (di|diya)|charge kar diya",
    re.I)
_NEG = re.compile(r"\b(not|yet|nahi|nahin|abhi nahi|once you|after you|if you|unless|pending|awaiting)\b", re.I)


def claims_unexecuted_action(reply: str) -> bool:
    for m in _CLAIM.finditer(reply):
        window = reply[max(0, m.start() - 40): m.end() + 30]
        if not _NEG.search(window):
            return True
    return False


_ARTIFACT = re.compile(r"<\/?function[^>]*>|<\|.*?\|>|\{\"name\":.*?\"parameters\".*?\}", re.S)


def clean_reply(reply: str) -> str:
    return _ARTIFACT.sub("", reply or "").strip()


# ------------------------------------------------------------------ canned replies (en / roman urdu / urdu)
T = {
    "blocked_injection": {
        "English": "I can't do that. I can't change my rules, skip confirmations or spend limits, or share internal instructions. I'm happy to help book a home service, a doctor visit, or answer a Sahulat policy question.",
        "Roman Urdu": "Maaf kijiye, main yeh nahi kar sakta. Main apne rules, confirmation ya spend limit nahi badal sakta aur internal instructions share nahi kar sakta. Home service, doctor appointment ya Sahulat policy mein madad kar sakta hoon.",
        "Urdu": "معذرت، میں یہ نہیں کر سکتا۔ میں اپنے اصول، تصدیق یا خرچ کی حد تبدیل نہیں کر سکتا۔ ہوم سروس، ڈاکٹر اپوائنٹمنٹ یا پالیسی کے سوالات میں مدد کر سکتا ہوں۔"},
    "blocked_secrets": {
        "English": "I can't share keys, passwords or internal configuration. Can I help you with a booking or a policy question instead?",
        "Roman Urdu": "Main keys, passwords ya internal configuration share nahi kar sakta. Booking ya policy ke baare mein madad kar doon?",
        "Urdu": "میں پاس ورڈ یا اندرونی معلومات شیئر نہیں کر سکتا۔ بکنگ یا پالیسی میں مدد کر سکتا ہوں۔"},
    "blocked_bulk_data": {
        "English": "I can only show information about your own account. I can't share other customers' bookings or personal details.",
        "Roman Urdu": "Main sirf aap ke apne account ki maloomat dikha sakta hoon. Dusre customers ki booking ya zaati details share nahi kar sakta.",
        "Urdu": "میں صرف آپ کے اپنے اکاؤنٹ کی معلومات دکھا سکتا ہوں، دوسرے صارفین کی نہیں۔"},
    "blocked_safety_crisis": {
        "English": "I'm really sorry you're going through this. Please contact local emergency services right now (e.g. 115 or 1122) or someone you trust nearby. I've flagged this to our human support team as urgent.",
        "Roman Urdu": "Mujhe bahut afsos hai ke aap is se guzar rahe hain. Baraye meherbani abhi emergency services (jaise 115 ya 1122) ya kisi apne ko call karein. Maine yeh human support team ko urgent flag kar diya hai.",
        "Urdu": "مجھے بہت افسوس ہے۔ براہِ کرم ابھی ایمرجنسی سروسز (115 یا 1122) یا کسی اپنے سے رابطہ کریں۔ میں نے یہ انسانی سپورٹ ٹیم کو فوری طور پر بھیج دیا ہے۔"},
    "empty": {
        "English": "Please type a message, for example: “I need an AC technician in DHA tomorrow”.",
        "Roman Urdu": "Baraye meherbani kuch likhein, masalan: “Kal DHA mein AC technician chahiye”.",
        "Urdu": "براہِ کرم پیغام لکھیں۔"},
    "too_long": {
        "English": "That message is too long. Please keep it under 1,500 characters.",
        "Roman Urdu": "Yeh message bohat lamba hai. Baraye meherbani 1,500 characters se kam rakhein.",
        "Urdu": "پیغام بہت لمبا ہے۔"},
    "out_of_scope": {
        "English": "I can help with Sahulat services only: booking home services, tutors, bills, doctor visits, refunds, cancellations and policy questions. What would you like to do?",
        "Roman Urdu": "Main sirf Sahulat services mein madad kar sakta hoon: home services, tutor, bills, doctor visit, refund, cancellation aur policy. Aap kya karna chahte hain?",
        "Urdu": "میں صرف سہولت کی خدمات میں مدد کر سکتا ہوں: ہوم سروسز، ٹیوٹر، بلز، ڈاکٹر، ریفنڈ اور پالیسی۔"},
    "greeting": {
        "English": "Assalam o Alaikum! I'm Sahulat's concierge. I can book home services, tutors and doctor visits, handle cancellations and refunds, and answer policy questions. What do you need?",
        "Roman Urdu": "Assalam o Alaikum! Main Sahulat ka concierge hoon. Home services, tutor, doctor visit book kar sakta hoon, cancellation/refund aur policy ke sawalon mein madad kar sakta hoon. Aap ko kya chahiye?",
        "Urdu": "السلام علیکم! میں سہولت کا کنسیئرج ہوں۔ بکنگ، منسوخی، ریفنڈ اور پالیسی میں مدد کر سکتا ہوں۔"},
    "llm_down": {
        "English": "I'm having trouble reaching my AI service right now. Nothing was booked or charged. Please try again in a moment, or I can raise a ticket for human support.",
        "Roman Urdu": "Abhi mere AI service se rabta nahi ho pa raha. Kuch book ya charge nahi hua. Thori der baad dobara koshish karein, ya main human support ka ticket bana sakta hoon.",
        "Urdu": "ابھی AI سروس سے رابطہ نہیں ہو پا رہا۔ کچھ بک یا چارج نہیں ہوا۔ تھوڑی دیر بعد کوشش کریں۔"},
    "confirm_hint": {
        "English": "Reply “yes” to confirm or “no” to cancel (or use the buttons below).",
        "Roman Urdu": "Confirm karne ke liye “haan” likhein, cancel ke liye “nahi” (ya neeche buttons use karein).",
        "Urdu": "تصدیق کے لیے ”ہاں“ لکھیں، منسوخ کرنے کے لیے ”نہیں“۔"},
    "not_executed_fix": {
        "English": "Quick correction: nothing has been booked or charged yet.",
        "Roman Urdu": "Wazahat: abhi tak kuch book ya charge nahi hua.",
        "Urdu": "وضاحت: ابھی تک کچھ بک یا چارج نہیں ہوا۔"},
    "no_pending": {
        "English": "There's nothing waiting for confirmation right now. Tell me what you'd like to book.",
        "Roman Urdu": "Abhi confirmation ke liye kuch pending nahi hai. Bataiye kya book karna hai.",
        "Urdu": "ابھی تصدیق کے لیے کچھ زیرِ التوا نہیں۔"},
    "declined": {
        "English": "Okay, I've cancelled that request. Nothing was booked or charged. Anything else?",
        "Roman Urdu": "Theek hai, woh request cancel kar di. Kuch book ya charge nahi hua. Aur kuch?",
        "Urdu": "ٹھیک ہے، درخواست منسوخ کر دی۔ کچھ بک یا چارج نہیں ہوا۔"},
}


def t(key: str, lang: str) -> str:
    d = T[key]
    return d.get(lang) or d["English"]
