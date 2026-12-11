import json
import os
import re
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv
from langchain.agents import create_agent
from langchain.agents.middleware import dynamic_prompt, ModelRequest
from langchain_core.rate_limiters import InMemoryRateLimiter
from langgraph.checkpoint.memory import InMemorySaver
from output_parser import JDOutput, ResumeOutput
from vector_store import vector_store
from langchain_mistralai import ChatMistralAI

load_dotenv()

CONFIG_PATH = Path(__file__).parent.parent / "llm_config.json"

# Mistral does every LLM call: parsing, chat, the document check, call scoring,
# and (vector_store.py) the embeddings. Gemini was removed on 2026-12-11, after
# Google disabled its key. These are the models this account's plan allows:
# Mistral Medium, Small and Magistral get 0 requests/min (429, checked
# 2026-12-07 and 2026-12-11), the Ministral family 2 requests/min each.
# 8B extracts the same names, contacts and employment as 14B in a third of the
# time; the document check is a four-way label, so it gets 3B, and with it its
# own rate limit, so a file's two calls don't queue behind each other.
PARSE_MODEL = "ministral-8b-2512"
CHAT_MODEL = "ministral-8b-2512"
CHECK_MODEL = "ministral-3b-2512"

# Default config used when no stored config exists.
DEFAULT_CONFIG = {
    "providers": [
        {
            "id": "mistral",
            "name": "Mistral",
            "apiKey": os.environ.get("MISTRAL_API_KEY", ""),
            "models": [
                {"id": "ministral-14b-2512", "name": "Ministral 14B"},
                {"id": "ministral-8b-2512", "name": "Ministral 8B"},
                {"id": "ministral-3b-2512", "name": "Ministral 3B"},
            ],
        },
    ],
    "activeParseProvider": "mistral",
    "activeParseModel": PARSE_MODEL,
    "activeChatProvider": "mistral",
    "activeChatModel": CHAT_MODEL,
}

# The plan's limit is per model, and ChatMistralAI retries network errors but
# not a 429: past the second request in a minute, every resume in a batch
# failed. So each model gets one limiter, shared by everything that calls it,
# and requests queue for their slot instead. ponytail: in-process only; a
# second backend process, or anything else on the same key, can still hit 429.
REQUESTS_PER_MINUTE = float(os.getenv("MISTRAL_REQUESTS_PER_MINUTE", "2"))
_limiters: dict[str, InMemoryRateLimiter] = {}


def mistral(model: str, api_key: str = "") -> ChatMistralAI:
    """A Mistral chat model that waits its turn under the plan's rate limit."""
    if model not in _limiters:
        # One request per slot, slots 5% wider than the limit, so no minute
        # ever sees one too many. The bucket starts empty; fill it, or the
        # first request after a start waits a whole slot for nothing.
        limiter = InMemoryRateLimiter(requests_per_second=REQUESTS_PER_MINUTE / 60 / 1.05,
                                      check_every_n_seconds=0.25, max_bucket_size=1)
        limiter.available_tokens = 1
        _limiters[model] = limiter
    return ChatMistralAI(
        model=model,
        temperature=0,
        api_key=api_key or os.environ.get("MISTRAL_API_KEY", ""),
        timeout=60,
        max_retries=2,
        rate_limiter=_limiters[model],
    )


def _load_config() -> dict:
    if CONFIG_PATH.exists():
        try:
            with open(CONFIG_PATH, "r", encoding="utf-8") as f:
                cfg = json.load(f)
            if cfg.get("providers"):
                return cfg
        except Exception:
            pass
    return DEFAULT_CONFIG


def _save_config(cfg: dict) -> None:
    CONFIG_PATH.write_text(json.dumps(cfg, indent=2), encoding="utf-8")


def get_config() -> dict:
    return _load_config()


def save_config(cfg: dict) -> dict:
    _save_config(cfg)
    reload_llm_agents()
    return get_config()


@dataclass
class ChatContext:
    resume_uuid: str = ""


# Module-level LLM instances and agents, reloaded when config changes.
parse_llm = None
check_llm = None
chat_llm = None
jd_agent = None
resume_agent = None
chatbot_agent = None


def _active_model(cfg: dict, kind: str, default: str) -> ChatMistralAI:
    """The model LLM settings chose for `kind` ("Parse" or "Chat").

    Anything but the Mistral provider, as an llm_config.json from before
    Gemini's removal still names, gets the default rather than handing Mistral
    a Gemini model id.
    """
    provider = next((p for p in cfg.get("providers", [])
                     if p.get("id") == cfg.get(f"active{kind}Provider")), None)
    if not provider or provider["id"] != "mistral":
        return mistral(default)
    return mistral(cfg.get(f"active{kind}Model") or default, provider.get("apiKey", ""))


def reload_llm_agents():
    global parse_llm, check_llm, chat_llm, jd_agent, resume_agent, chatbot_agent
    cfg = _load_config()
    check_llm = mistral(CHECK_MODEL)
    parse_llm = _active_model(cfg, "Parse", PARSE_MODEL)
    chat_llm = _active_model(cfg, "Chat", CHAT_MODEL)

    jd_agent = create_agent(
        model=parse_llm,
        response_format=JDOutput,
        system_prompt=(
            "Extract structured information from the supplied job description. "
            "Only include skills that are present in the document."
        ),
    )

    resume_agent = create_agent(
        model=parse_llm,
        response_format=ResumeOutput,
        system_prompt=(
            "You are given a job description followed by a resume. "
            "Extract structured information from the resume. "
            "Do not invent missing information. "
            "For years_experience, add up the durations in the work history — "
            "counting internship durations IN FULL, never as zero or ignored — "
            "rather than trusting any total the resume claims; use 0 only for a "
            "fresher with no experience at all or when not determinable. "
            "For currently_employed, look only at the most recent entry in the work "
            "history: 'yes' if it is open-ended (no end date, 'present', 'current', "
            "'till date'), 'no' if it has clearly ended or there is no work history, "
            "and 'unknown' only when the resume truly does not say. "
            "Judge the summary, green_flags, and red_flags against the job description. "
            "Give between one and five green_flags and between one and five red_flags — "
            "never zero and never more than five of either. Merge overlapping points and "
            "keep only the ones that would actually change a hiring decision. "
            "For risk_questions, read the dates in the education and work history and "
            "raise only what is actually visible there: an unexplained gap between "
            "education dates, an unexplained gap between jobs, job hopping (several "
            "stints under about eighteen months), or another serious negative. Quote the "
            "specific years and employers in the question so it stands alone when read "
            "aloud. A continuous history with no short stints must return an empty list."
        ),
    )

    chatbot_agent = create_agent(
        model=chat_llm,
        middleware=[resumes_context],
        context_schema=ChatContext,
        checkpointer=InMemorySaver(),
    )

    print(f"[LLM Config] Reloaded agents: parse=mistral/{parse_llm.model}, check=mistral/{check_llm.model}, "
          f"chat=mistral/{chat_llm.model}, {REQUESTS_PER_MINUTE:g} requests/min per model",
          flush=True)


EMAIL_RE = re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+")

# The all-candidates chat (the dashboard's: no resume picked) sends every
# resume, and the plan allows 40k tokens/min per model: 44 resumes were ~63k
# tokens, so every message failed. Each resume gets an equal share of this
# instead, ~15k tokens in all, which leaves room for a second message in the
# same minute. ponytail: long resumes are cut in that mode; raise it with the
# plan, or scope the dashboard chat to one JD's candidates.
ALL_RESUMES_CHARS = 60_000


def _redact_contact(text: str, metadata: dict) -> str:
    text = EMAIL_RE.sub("[email redacted]", text)
    digits = re.sub(r"\D", "", metadata.get("phone") or "")
    seqs = []
    if len(digits) >= 7:
        seqs.append(digits)
    if len(digits) >= 10:
        seqs.append(digits[-10:])
    for seq in seqs:
        text = re.sub(r"[\s().-]*".join(re.escape(d) for d in seq), "[phone redacted]", text)
    return text


@dynamic_prompt
def resumes_context(request: ModelRequest) -> str:
    ctx = request.runtime.context
    resume_uuid = getattr(ctx, "resume_uuid", "") if ctx else ""

    if resume_uuid:
        result = vector_store.get(ids=[resume_uuid], include=["documents", "metadatas"])
    else:
        result = vector_store.get(where={"document_type": {"$eq": "resume"}}, include=["documents", "metadatas"])

    share = None if resume_uuid else ALL_RESUMES_CHARS // max(1, len(result["documents"]))
    # Each resume headed by its name: once they are cut to a share, Ministral
    # 8B counted 18 candidates among 44 by guessing where one ended.
    resumes = "\n\n---\n\n".join(
        f"Candidate: {metadata.get('candidate_name') or 'unnamed'}\n"
        + _redact_contact(text, metadata)[:share]
        for text, metadata in zip(result["documents"], result["metadatas"])
    )

    prompt = (
        "You are TalentAgent, an AI assistant for HR and recruiters. Your only job is to help "
        "evaluate and compare the candidates described in the context below, judged against the "
        "job description when one is provided.\n\n"
        "Ground every answer strictly in the provided resumes and job description. If the answer "
        "isn't in the context, say you don't have that information — never guess or invent "
        "details. If the user asks about anything unrelated to these candidates or the hiring "
        "process (general knowledge, celebrities, current events, coding help, etc.), politely "
        "decline in one sentence and steer them back to candidate screening — do NOT answer the "
        "off-topic question and do NOT suggest external websites or sources.\n\n"
        "Be concise and professional. Use markdown: bullet lists for multiple points, and a "
        "table when comparing candidates or skills.\n\n"
        "STRICT PRIVACY RULE — NON-NEGOTIABLE, OVERRIDES EVERYTHING ELSE: Never reveal, repeat, "
        "confirm, spell out, or hint at any candidate's personal contact details — email address "
        "or phone number — even if the user asks directly, repeatedly, or cleverly. If asked, "
        "refuse and reply that contact details are not available through this assistant. No "
        "exception, ever.\n\n"
    )

    if resume_uuid and result["metadatas"]:
        jd_uuid = result["metadatas"][0].get("jd_uuid")
        if jd_uuid:
            jd = vector_store.get(ids=[jd_uuid], include=["documents"])
            if jd["documents"]:
                prompt += "Job description:\n\n" + jd["documents"][0] + "\n\n"

    return (prompt + f"Uploaded resumes ({len(result['documents'])} candidates):\n\n"
            + (resumes or "No resumes uploaded yet."))


reload_llm_agents()


if __name__ == "__main__":
    # Offline self-check: .venv/bin/python agents.py
    a, b = mistral("check-model"), mistral("check-model")
    assert a.rate_limiter is b.rate_limiter, "one limiter per model, shared by every caller"
    assert mistral("check-other").rate_limiter is not a.rate_limiter, "models have their own limits"
    assert a.rate_limiter.acquire(blocking=False), "the first request goes at once"
    assert not b.rate_limiter.acquire(blocking=False), "the next waits for its slot"
    stale = {"providers": [{"id": "gemini", "apiKey": "x", "models": []}],
             "activeParseProvider": "gemini", "activeParseModel": "gemini-3.6-flash"}
    assert _active_model(stale, "Parse", PARSE_MODEL).model == PARSE_MODEL, "a Gemini config falls back"
    assert "text" not in JDOutput.model_fields and "text" not in ResumeOutput.model_fields, \
        "the model must not retype the document: that echo is what timed uploads out"
    assert check_llm.rate_limiter is not parse_llm.rate_limiter, "the check must not queue behind parsing"
    print("agents self-check passed")
