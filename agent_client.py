import os
import json
import logging
from agents import (
    Agent,
    Runner,
    AsyncOpenAI,
    set_default_openai_client,
    set_tracing_disabled,
    ModelSettings,
    RunConfig,
)
from agents.models.openai_provider import OpenAIProvider
from agents.mcp import MCPServerSse

OPENAI_API_KEY = os.getenv("OPENAI_API_KEY", "<YOUR_OPENAI_API_KEY>")
OPENAI_MODEL = os.getenv("OPENAI_MODEL", "gpt-5.1")
MCP_SERVER_URL = os.getenv("MCP_SERVER_URL", "http://127.0.0.1:8888/sse")

OPENROUTER_API_KEY = os.getenv("OPENROUTER_API_KEY")
OPENROUTER_MODEL = os.getenv("OPENROUTER_MODEL")
OPENROUTER_FALLBACK_MODEL = os.getenv("OPENROUTER_FALLBACK_MODEL")
OPENROUTER_BASE_URL = "https://openrouter.ai/api/v1"

USE_OPENROUTER = bool(OPENROUTER_API_KEY and OPENROUTER_MODEL)

# One history directory per bot: all bots run from the same checkout, and a
# shared chat_history/<chat_id>.json made them overwrite each other's memory.
HISTORY_DIR = os.path.join("chat_history", os.getenv("BOT_USERNAME") or "default")
NEUTRAL_INSTRUCTIONS = "Выполни задачу точно. Верни только результат, без пояснений."
MAX_HISTORY = 20  # Keep last N messages (user + assistant) per chat

if USE_OPENROUTER:
    openai_client = AsyncOpenAI(api_key=OPENROUTER_API_KEY, base_url=OPENROUTER_BASE_URL)
    _openrouter_provider = OpenAIProvider(openai_client=openai_client, use_responses=False)
    set_tracing_disabled(True)
else:
    openai_client = AsyncOpenAI(api_key=OPENAI_API_KEY)
    _openrouter_provider = None
set_default_openai_client(openai_client)


_agent: Agent | None = None
_mcp_server: MCPServerSse | None = None
_system_history: list[dict] = []
_histories: dict[int, list[dict]] = {}  # chat_id -> last N user messages

# Optional reply check set by main: (reply, message_being_answered) -> reason or None.
# A flagged reply is regenerated once with the reason; if it fails again the bot stays silent.
reply_checker = None


def _make_agent(bot_name: str, system_prompt: str, model_name: str, *, with_tools: bool = True) -> Agent:
    return Agent(
        name=bot_name,
        instructions=system_prompt,
        tools=[],
        mcp_servers=[_mcp_server] if (with_tools and _mcp_server is not None) else [],
        model=model_name,
    )


def _current_model() -> str:
    return OPENROUTER_MODEL if USE_OPENROUTER else OPENAI_MODEL


def _should_try_openrouter_fallback(err: Exception) -> bool:
    status_code = getattr(err, "status_code", None)
    if status_code in (404, 429):
        return True
    if isinstance(status_code, int) and status_code >= 500:
        return True
    return False


def _normalize_history(history: list[dict]) -> list[dict]:
    """Convert plain text content to the typed format expected by the model API.

    When using OpenRouter (Chat Completions API), content stays as plain strings.
    When using OpenAI (Responses API), content uses typed blocks (input_text/output_text).
    """
    normalized = []

    for msg in history:
        msg_copy = dict(msg)
        msg_copy.pop("reasoning", None)
        if msg_copy.get("type") in ("reasoning", "output_reasoning"):
            continue
        role = msg_copy.get("role")
        content = msg_copy.get("content")

        if role == "system":
            normalized.append(msg_copy)
            continue

        # Chat Completions API (OpenRouter): keep content as plain strings
        # and strip to only role+content to avoid confusing strict providers.
        if USE_OPENROUTER:
            if isinstance(content, list):
                # Extract text from typed blocks into a plain string
                texts = []
                for item in content:
                    if isinstance(item, dict) and "text" in item:
                        texts.append(item["text"])
                    elif isinstance(item, str):
                        texts.append(item)
                msg_copy["content"] = "\n".join(texts) if texts else ""
            elif not isinstance(content, str):
                msg_copy["content"] = str(content) if content else ""
            # Strip to only role + content — strict providers reject unknown fields
            clean = {"role": msg_copy["role"], "content": msg_copy["content"]}
            if clean["content"]:
                normalized.append(clean)
            continue

        # Responses API (OpenAI): use typed content blocks
        if role in ("user", "bot"):
            target_type = "input_text"
        elif role == "assistant":
            target_type = "output_text"
        else:
            target_type = "input_text"

        if isinstance(content, list):
            new_content = []
            for item in content:
                if isinstance(item, dict):
                    item_copy = dict(item)
                    current_type = item_copy.get("type")
                    if current_type in ("input_image", "input_file", "computer_screenshot", "summary_text", "refusal"):
                        new_content.append(item_copy)
                        continue
                    if current_type in ("text", "input_text", "output_text"):
                        item_copy["type"] = target_type
                    new_content.append(item_copy)
                else:
                    new_content.append(item)
            msg_copy["content"] = new_content
        elif isinstance(content, str):
            msg_copy["content"] = [{"type": target_type, "text": content}]

        normalized.append(msg_copy)

    return normalized


async def create_thread_with_system_prompt(
    system_prompt: str, bot_name: str | None = None
) -> None:
    """Initialize the agent with a system prompt."""
    global _agent, _system_history, _histories, _mcp_server
    if bot_name is None:
        bot_name = os.getenv("BOT_USERNAME", "telebot")
    _mcp_server = MCPServerSse(
        params={"url": MCP_SERVER_URL, "sse_read_timeout": 60 * 30},
        client_session_timeout_seconds=30,
    )
    await _mcp_server.connect()
    _agent = _make_agent(bot_name, system_prompt, _current_model())
    _system_history = [{"role": "system", "content": system_prompt}]


async def ask_agent(contents: list[dict], chat_id: int, *, tool_choice: str | None = None) -> str:
    """Send message contents to the agent and return its reply.

    History is simple: system prompt + last MAX_HISTORY user messages + new contents.
    Only user messages from contents are stored in history.
    """
    if _agent is None:
        raise RuntimeError("Agent not initialized")

    # Store user messages from contents into history
    history = _histories.get(chat_id, [])
    image_turns: dict[int, dict] = {}  # history index -> original message with the image
    for msg in contents:
        if msg.get("role") == "user":
            content = msg.get("content")
            # For messages with images, store only the text parts (file IDs expire)
            if isinstance(content, list) and any(
                isinstance(item, dict) and item.get("type") == "input_image"
                for item in content
            ):
                texts = [
                    item.get("text", "")
                    for item in content
                    if isinstance(item, dict) and item.get("type") != "input_image" and "text" in item
                ]
                summary = " ".join(texts).strip() or "[user sent a photo]"
                history.append({"role": "user", "content": summary})
                image_turns[len(history) - 1] = msg
                continue
            history.append(msg)

    # Build API input: system prompt + history + non-user hints from contents.
    # History keeps only the text of an image message (file IDs expire), but THIS
    # call must carry the image itself — it used to be dropped here, so the
    # OpenAI bot answered every photo with "у меня фото не видно".
    api_history = list(_system_history) + [image_turns.get(i, m) for i, m in enumerate(history)]
    for msg in contents:
        if msg.get("role") != "user" and msg not in api_history:
            api_history.append(msg)

    api_history = _normalize_history(api_history)
    logging.debug(f"[ask_agent] Chat {chat_id}: sending {len(api_history)} messages")

    reply = await _run(_agent, _system_history[0]["content"], api_history, f"chat {chat_id}",
                       tool_choice=tool_choice, with_tools=True)

    if reply_checker is not None:
        answered = _answered_text(contents)
        problem = reply_checker(reply, answered)
        if problem:
            logging.info(f"[check] chat {chat_id}: {problem}; retrying. Rejected: {reply[:200]!r}")
            retry_history = api_history + _normalize_history([{
                "role": "system",
                "content": (
                    f"Твой вариант ответа «{reply}» не годится: {problem}. "
                    "Напиши заново: другая мысль, свои слова, коротко, только кириллицей."
                ),
            }])
            reply = await _run(_agent, _system_history[0]["content"], retry_history, f"chat {chat_id} retry",
                               tool_choice=tool_choice, with_tools=True)
            problem = reply_checker(reply, answered)
            if problem:
                logging.info(f"[check] chat {chat_id}: still {problem}; staying silent. Rejected: {reply[:200]!r}")
                _histories[chat_id] = history[-MAX_HISTORY:]
                return ""

    # Store assistant response in history so model knows what it already said
    history.append({"role": "assistant", "content": reply})

    # Trim history to last MAX_HISTORY messages
    _histories[chat_id] = history[-MAX_HISTORY:]

    return reply


async def _run(agent: Agent, instructions: str, api_history: list[dict], label: str, *,
               tool_choice: str | None = None, with_tools: bool) -> str:
    """Run ``agent`` on ``api_history`` with the OpenRouter fallback / MCP reconnect."""
    run_cfg_kwargs = {}
    if _openrouter_provider:
        run_cfg_kwargs["model_provider"] = _openrouter_provider
    if tool_choice:
        run_cfg_kwargs["model_settings"] = ModelSettings(tool_choice=tool_choice)
    run_cfg = RunConfig(**run_cfg_kwargs) if run_cfg_kwargs else None
    try:
        result = await Runner.run(agent, api_history, run_config=run_cfg)
    except Exception as first_err:
        if USE_OPENROUTER and OPENROUTER_FALLBACK_MODEL and _should_try_openrouter_fallback(first_err):
            logging.warning(f"[ask_agent] {label}: primary model failed ({first_err!r}), trying fallback {OPENROUTER_FALLBACK_MODEL}")
            fallback_agent = _make_agent(agent.name, instructions, OPENROUTER_FALLBACK_MODEL, with_tools=with_tools)
            result = await Runner.run(fallback_agent, api_history, run_config=run_cfg)
        else:
            if _mcp_server is None or not with_tools:
                raise
            logging.warning(f"[ask_agent] {label}: Runner failed ({first_err!r}), reconnecting MCP")
            try:
                await _mcp_server.cleanup()
            except Exception:
                pass
            await _mcp_server.connect()
            result = await Runner.run(agent, api_history, run_config=run_cfg)
    return str(result.final_output)


async def ask_stateless(instruction: str, text: str = "", *, persona: bool = False) -> str:
    """One-off model call that never touches any chat history.

    ``persona=True`` keeps the bot's system prompt (for restyling a caption);
    otherwise a neutral instruction is used, so the persona can't refuse or
    answer in character (that is how a refusal once became an image prompt).
    """
    if _agent is None:
        raise RuntimeError("Agent not initialized")
    instructions = _system_history[0]["content"] if (persona and _system_history) else NEUTRAL_INSTRUCTIONS
    agent = _make_agent(_agent.name, instructions, _current_model(), with_tools=False)
    messages = [{"role": "system", "content": instruction}]
    if text:
        messages.append({"role": "user", "content": text})
    return await _run(agent, instructions, _normalize_history(messages), "stateless", with_tools=False)


async def shutdown() -> None:
    """Close the MCP connection from the task that opened it (avoids the anyio
    'exit cancel scope in a different task' traceback on every restart)."""
    global _mcp_server
    if _mcp_server is None:
        return
    try:
        await _mcp_server.cleanup()
    except BaseException as e:  # noqa: BLE001 - best effort during shutdown
        logging.debug(f"[shutdown] MCP cleanup: {e!r}")
    _mcp_server = None


def _answered_text(contents: list[dict]) -> str | None:
    """Text of the chat message this call answers ("sender: text" -> "text"), if any."""
    for msg in reversed(contents):
        if msg.get("role") == "user" and isinstance(msg.get("content"), str):
            text = msg["content"]
            head, sep, tail = text.partition(": ")
            return tail if sep and " " not in head else text
    return None


# === History Management ===


def get_history(chat_id: int) -> list[dict] | None:
    return _histories.get(chat_id)


def clear_history(chat_id: int) -> None:
    global _histories
    if chat_id in _histories:
        del _histories[chat_id]


def save_histories_to_disk() -> None:
    os.makedirs(HISTORY_DIR, exist_ok=True)
    for chat_id, history in _histories.items():
        file_path = os.path.join(HISTORY_DIR, f"{chat_id}.json")
        try:
            with open(file_path, "w", encoding="utf-8") as f:
                json.dump(history, f, ensure_ascii=False, indent=2)
        except Exception as e:
            logging.error(f"[save_histories] Error saving chat {chat_id}: {e}")
    logging.debug(f"[save_histories] Saved {len(_histories)} chats")


def inject_external_message(chat_id: int, username: str, text: str) -> None:
    """Add another bot's message into chat history as a user message."""
    history = _histories.get(chat_id, [])
    history.append({"role": "user", "content": f"{username}: {text}"})
    _histories[chat_id] = history[-MAX_HISTORY:]


def load_histories_from_disk() -> None:
    global _histories
    if not os.path.exists(HISTORY_DIR):
        return
    for filename in os.listdir(HISTORY_DIR):
        if not filename.endswith(".json"):
            continue
        try:
            chat_id = int(filename[:-5])
            with open(os.path.join(HISTORY_DIR, filename), "r", encoding="utf-8") as f:
                raw = json.load(f)
            # Keep user and assistant messages — discard old SDK-format entries
            clean = [m for m in raw if isinstance(m, dict) and m.get("role") in ("user", "assistant")]
            _histories[chat_id] = clean[-MAX_HISTORY:]
        except (ValueError, json.JSONDecodeError) as e:
            logging.error(f"[load_histories] Error loading {filename}: {e}")
    logging.info(f"[load_histories] Loaded {len(_histories)} chats from {HISTORY_DIR}")
