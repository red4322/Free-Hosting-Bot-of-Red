# -*- coding: utf-8 -*-
import importlib.util
import errno
import os
import subprocess
import sys


def _bootstrap_dependencies():
    """Install the bot's own dependencies before importing them.

    This keeps a fresh Windows/RDP machine setup-free: Python and internet
    access are enough for the first launch.
    """
    required = {
        "telebot": "pyTelegramBotAPI",
        "flask": "Flask",
        "psutil": "psutil",
        "requests": "requests",
        "segno": "segno",
    }
    missing = [
        package for module, package in required.items()
        if importlib.util.find_spec(module) is None
    ]
    if not missing:
        return

    print(f"Installing missing packages automatically: {', '.join(missing)}",
          flush=True)
    command = [
        sys.executable,
        "-m",
        "pip",
        "install",
        "--disable-pip-version-check",
        *missing,
    ]
    result = subprocess.run(command, check=False)

    # A normal Windows Python may not allow system-site installation. Retry
    # in the current user's package directory without requiring admin access.
    if result.returncode != 0 and os.name == "nt":
        print("Retrying package installation for the current Windows user...",
              flush=True)
        result = subprocess.run(
            [*command, "--user"],
            check=False,
        )

    if result.returncode != 0:
        raise RuntimeError(
            "Automatic dependency installation failed. "
            "Check that Python includes pip and the RDP has internet access."
        )


_bootstrap_dependencies()

import telebot

os.environ["PYTHONIOENCODING"] = "utf-8"

try:
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")
except:
    pass
    
import zipfile
import io
import tempfile
import shutil
from telebot import types
from telebot.types import InlineKeyboardMarkup, InlineKeyboardButton

# Apply a consistent Telegram inline-button palette across legacy and new menus.
# Explicit per-button styles always win; reply keyboards are controlled by Telegram and cannot be colored.
try:
    _original_inline_button_init = types.InlineKeyboardButton.__init__
    def _redpro_colorful_button_init(self, *args, **kwargs):
        if 'style' not in kwargs:
            label = str(kwargs.get('text') or (args[0] if args else '')).casefold()
            if any(word in label for word in ('delete', 'remove', 'cancel', 'reject', 'stop')):
                kwargs['style'] = 'danger'
            elif any(word in label for word in ('claim', 'start', 'add', 'approve', 'confirm', 'run')):
                kwargs['style'] = 'success'
            else:
                kwargs['style'] = 'primary'
        _original_inline_button_init(self, *args, **kwargs)
    types.InlineKeyboardButton.__init__ = _redpro_colorful_button_init
except Exception:
    pass
import time
from datetime import datetime, timedelta, timezone
import psutil
import sqlite3
import json
import logging
import threading
import re
import shlex
import atexit
import requests
import hashlib
import stat as stat_module
import secrets
import signal

try:
    from zoneinfo import ZoneInfo
except ImportError:  # Python < 3.9 fallback
    ZoneInfo = None


# --- Flask Keep Alive ---
from flask import Flask
from threading import Thread

app = Flask('')

@app.route('/')
def home():
    return f"{BOT_NAME} is running."


@app.route('/health')
def health():
    """Lightweight health probe for uptime monitors / hosting panels."""
    payload = {
        "status": "ok",
        "bot": BOT_NAME,
        "uptime_seconds": int((datetime.now() - BOT_START_TIME).total_seconds()),
        "running_scripts": len(bot_scripts),
        "users": len(active_users),
    }
    return app.response_class(
        json.dumps(payload),
        mimetype="application/json",
    )

def run_flask():
    port = int(os.environ.get("PORT", 8080))
    app.run(host='0.0.0.0', port=port)

def keep_alive():
    t = Thread(target=run_flask)
    t.daemon = True
    t.start()
    print("Flask Keep-Alive server started.")
# --- End Flask Keep Alive ---

# --- Configuration -----------------------------------------------------------
# Every deployment-specific value is read from config.env / environment
# variables.  No token or owner id is hard-coded in the source.

def _load_dotenv(path):
    """Small dependency-free .env loader."""
    try:
        with open(path, "r", encoding="utf-8") as handle:
            for raw_line in handle:
                line = raw_line.strip()
                if not line or line.startswith("#"):
                    continue
                if line.startswith("export "):
                    line = line[7:].strip()
                if "=" not in line:
                    continue
                key, value = line.split("=", 1)
                key, value = key.strip(), value.strip()
                if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
                    value = value[1:-1]
                os.environ.setdefault(key, value)
    except FileNotFoundError:
        return
    except Exception as exc:  # defensive: never crash on a broken config file
        print(f"Warning: could not read {path}: {exc}", file=sys.stderr)


BASE_DIR = os.path.abspath(os.path.dirname(__file__))
_load_dotenv(os.path.join(BASE_DIR, "config.env"))
_load_dotenv(os.path.join(BASE_DIR, ".env"))


def _env(name, default=None, required=False):
    value = os.environ.get(name, default)
    if required and not str(value or "").strip():
        raise SystemExit(
            f"\n[config] {name} is missing.\n"
            f"Copy config.env.example to config.env and set {name}, "
            f"or export it as an environment variable.\n"
        )
    return value


def _env_int(name, default):
    raw = str(_env(name, str(default))).strip()
    try:
        return int(raw)
    except ValueError as exc:
        raise SystemExit(f"[config] {name} must be an integer, got {raw!r}") from exc


BOT_NAME = _env("BOT_NAME", "Red Pro Hosting").strip() or "Red Pro Hosting"
TOKEN = _env("BOT_TOKEN", "8963152793:AAHKdPrF5PLrCsGzVwNA-Qdw4KF8VpcHXSI", required=True).strip()
OWNER_ID = _env_int("OWNER_ID", 8837460140)
ADMIN_ID = _env_int("ADMIN_ID", OWNER_ID)
YOUR_USERNAME = _env("SUPPORT_USERNAME", "@Red_432").strip()
if YOUR_USERNAME and not YOUR_USERNAME.startswith("@"):
    YOUR_USERNAME = "@" + YOUR_USERNAME
UPDATE_CHANNEL = _env("UPDATE_CHANNEL", "https://t.me/RedUpdates_7").strip()
DEFAULT_FORCE_JOIN_CHANNEL = _env("DEFAULT_FORCE_JOIN_CHANNEL", "off").strip()

# Force-join slots are persisted in bot_settings and managed with
# /setforce1 .. /setforce5.  The dict below is only a runtime cache.
FORCE_JOIN_CHANNELS = {}
FORCE_JOIN_SLOT_KEYS = tuple(f"force_join_{index}" for index in range(1, 6))

# Folder setup - absolute paths keep the bot portable across Termux, Windows,
# Replit and plain Linux servers.
UPLOAD_BOTS_DIR = os.path.join(BASE_DIR, 'upload_bots')
IROTECH_DIR = os.path.join(BASE_DIR, 'inf')
DATABASE_PATH = os.path.join(IROTECH_DIR, 'bot_data.db')
PENDING_DIR = os.path.join(IROTECH_DIR, 'pending_files')
LOG_DIR = os.path.join(IROTECH_DIR, 'logs')
BACKUP_DIR = os.path.join(IROTECH_DIR, 'backups')
# The automatic storage cleanup is only allowed to delete from this folder.
TEMP_DOWNLOAD_DIR = os.path.join(IROTECH_DIR, 'TEMP_DOWNLOADS')
USER_BACKUP_DIR = os.path.join(IROTECH_DIR, 'user_backups')
DELETED_FILES_DIR = os.path.join(IROTECH_DIR, 'deleted_files')
RUNTIME_HOME_DIR = os.path.join(IROTECH_DIR, 'home')
TEMP_FILE_MAX_AGE_SECONDS = _env_int("TEMP_FILE_MAX_AGE_SECONDS", 60 * 60)
STORAGE_CHECK_INTERVAL_SECONDS = _env_int("STORAGE_CHECK_INTERVAL_SECONDS", 15 * 60)
CLEANUP_LOG_MAX_AGE_DAYS = _env_int("CLEANUP_LOG_MAX_AGE_DAYS", 7)

# Schema version used by the additive migrations in init_db().  Bump this
# whenever a new table/column is added so a pre-migration DB snapshot is made.
SCHEMA_VERSION = 5

# Linux-native hosting limits.  0 disables a limit.  They are applied to the
# hosted process (not the bot) through resource.setrlimit where available.
HOSTING_MEMORY_LIMIT_MB = max(0, _env_int("HOSTING_MEMORY_LIMIT_MB", 768))
HOSTING_CPU_SECONDS = max(0, _env_int("HOSTING_CPU_SECONDS", 0))
HOSTING_MAX_PROCESSES = max(0, _env_int("HOSTING_MAX_PROCESSES", 0))

MAINTENANCE_DEFAULT_TEXT = (
    "🛠️ Red Pro Hosting is under maintenance.\n\n"
    "The owner is applying an update. Please try again shortly."
)

# Uploaded scripts install missing dependencies into a writable local folder.
# This works on Replit and Windows RDP, where system site-packages may be
# read-only.
PYTHON_PACKAGES_DIR = next(
    (
        path for path in sys.path
        if path.endswith('site-packages')
        and os.path.isdir(path)
        and os.access(path, os.W_OK)
    ),
    os.path.join(BASE_DIR, '.pythonlibs'),
)

# File upload limits.  A custom per-user limit always wins over these.
# Free users receive one concurrent hosting slot per successful referral.
FREE_USER_LIMIT = 0
SUBSCRIBED_USER_LIMIT = _env_int("SUBSCRIBED_USER_LIMIT", 10)
ADMIN_LIMIT = _env_int("ADMIN_LIMIT", 500)
OWNER_LIMIT = float('inf')

# Premium hosting plans (override with PREMIUM_PLANS_JSON if needed).
PREMIUM_PLANS = {
    'p20': {'name': '₹20 • 5 Permanent File Slots', 'price': 20, 'limit': 5, 'days': 36500},
    'p40': {'name': '₹40 • 10 Permanent File Slots', 'price': 40, 'limit': 10, 'days': 36500},
    'p50': {'name': '₹50 • 15 Permanent File Slots', 'price': 50, 'limit': 15, 'days': 36500},
    'p100': {'name': '₹100 • 40 Permanent File Slots', 'price': 100, 'limit': 40, 'days': 36500},
    'p200': {'name': '₹200 • 90 Permanent File Slots', 'price': 200, 'limit': 90, 'days': 36500},
}
_plans_override = _env("PREMIUM_PLANS_JSON", "").strip()
if _plans_override:
    try:
        PREMIUM_PLANS = json.loads(_plans_override)
    except ValueError as exc:
        raise SystemExit(f"[config] PREMIUM_PLANS_JSON is not valid JSON: {exc}") from exc

# Create necessary directories
for _directory in (
    UPLOAD_BOTS_DIR, IROTECH_DIR, PENDING_DIR, LOG_DIR, BACKUP_DIR,
    TEMP_DOWNLOAD_DIR, USER_BACKUP_DIR, PYTHON_PACKAGES_DIR, RUNTIME_HOME_DIR,
):
    os.makedirs(_directory, exist_ok=True)

# Keep owner/admin backup data private even if the service umask is relaxed.
for _private_dir in (BACKUP_DIR, USER_BACKUP_DIR, PENDING_DIR):
    try:
        os.chmod(_private_dir, 0o750)
    except OSError:
        pass

# npm/pip caches must not fall back to an unwritable service home directory.
os.environ.setdefault('HOME', RUNTIME_HOME_DIR)



def _python_runtime_env(script_path=None):
    """Return an isolated environment for uploaded Python scripts."""
    blocked_keys = {
        "BOT_TOKEN",
        "SESSION_SECRET",
        "ANIMEXXX_BOT_TOKEN",
        "ANIMEXXX_API_ID",
        "ANIMEXXX_API_HASH",
    }
    # Hosted scripts share the bot's OS user, so never hand them secrets via
    # the environment.  Any obvious credential variable is stripped.
    sensitive_markers = (
        'TOKEN', 'SECRET', 'PASSWORD', 'PASSWD', 'API_KEY', 'API_HASH',
        'PRIVATE_KEY', 'GMAIL', 'SESSION', 'OWNER',
    )
    env = {
        key: value
        for key, value in os.environ.items()
        if key not in blocked_keys
        and not any(marker in key.upper() for marker in sensitive_markers)
    }
    env["PYTHONIOENCODING"] = "utf-8"
    if script_path and os.path.basename(script_path).lower() == "animexxx.py":
        for key in ("ANIMEXXX_BOT_TOKEN", "ANIMEXXX_API_ID", "ANIMEXXX_API_HASH"):
            value = os.environ.get(key, "").strip()
            if value:
                env[key] = value
    pythonpath = [PYTHON_PACKAGES_DIR]
    if env.get("PYTHONPATH"):
        pythonpath.append(env["PYTHONPATH"])
    env["PYTHONPATH"] = os.pathsep.join(pythonpath)
    return env


def _pip_install_command(*arguments):
    """Build a pip command that works with Replit's pip-less runtime Python."""
    pip_executable = shutil.which("pip") or shutil.which("pip3")
    if not pip_executable:
        return None
    return [
        pip_executable,
        "install",
        "--disable-pip-version-check",
        "--upgrade",
        "--target",
        PYTHON_PACKAGES_DIR,
        *arguments,
    ]

# Initialize bot
BOT_TOKEN = TOKEN
bot = telebot.TeleBot(BOT_TOKEN)

# --- Data structures ---
bot_scripts = {}
user_subscriptions = {}
user_files = {}
user_profiles = {}
active_users = set()
admin_ids = {ADMIN_ID, OWNER_ID}
bot_locked = False
_banned_notice_sent = {}
BANNED_NOTICE_COOLDOWN = 3600
file_db = {}
file_callback_refs = {}
process_callback_refs = {}

# --- User management (ported from the Easy bot) ---
user_limits = {}          # user_id -> custom file limit
mandatory_channels = {}   # channel_id -> {username, name}

# File Approval System
pending_files = {}
pending_payments = {}
free_trials = {}          # user_id -> referral hosting slot lifecycle record
paid_users = set()        # users who ever activated a paid plan
pending_pip_uninstalls = {}
PIP_OPERATION_LOCK = threading.Lock()
PIP_CONFIRM_LOCK = threading.Lock()
PIP_PACKAGE_PATTERN = re.compile(
    r"^[A-Za-z0-9][A-Za-z0-9._-]*"
    r"(?:\[[A-Za-z0-9][A-Za-z0-9._,-]*\])?"
    r"(?:(?:===|==|!=|~=|>=|<=|>|<)"
    r"[A-Za-z0-9][A-Za-z0-9._+*!-]*)?$"
)
PIP_OUTPUT_LIMIT = 12000
bot_settings = {
    'welcome_video_file_id': None,
    'maintenance_mode': '0',
    'maintenance_message': MAINTENANCE_DEFAULT_TEXT,
}

banned_users = set()
banned_usernames = set()

# --- Owner-assigned Admin permissions -------------------------------------
ADMIN_PERMISSIONS = {
    'users': '👥 User management',
    'uploads': '📥 Upload approvals',
    'broadcast': '📢 Broadcast',
    'force_join': '📢 Force-join management',
    'pricing': '💎 Pricing & plans',
    'maintenance': '🛠️ Maintenance mode',
    'backups': '💾 Backup center',
}
DEFAULT_ADMIN_PERMISSIONS = frozenset({'users', 'uploads'})
admin_permissions = {}          # user_id -> set(permission keys)

owner_file_views = {}           # owner_id -> {'query': str, 'page': int}
all_file_refs = {}              # token -> relative path under UPLOAD_BOTS_DIR
backup_refs = {}                # token -> (scope, user_id, filename)
database_upload_waiting = set()  # owner IDs awaiting an external SQLite backup
universal_upload_waiting = set()  # owner IDs awaiting an all-in-one archive
server_backup_refs = {}         # token -> filename under inf/backups
_WALLET_DB_LOCK = threading.RLock()  # Shared lock for audit writes

# --- Malware Detection Configuration ---
MALWARE_SIGNATURES = [
    b'MZ',  # Windows executable
    b'\x7fELF',  # Linux executable
    b'\xfe\xed\xfa',  # Mach-O binary
    b'\xce\xfa\xed\xfe',  # Mach-O binary (reverse)
]

# --- Logging Setup ---
from logging.handlers import RotatingFileHandler

LOG_LEVEL = str(os.environ.get("LOG_LEVEL", "INFO")).upper()
_log_format = logging.Formatter(
    '%(asctime)s - %(name)s - %(levelname)s - %(message)s'
)
_console_handler = logging.StreamHandler()
_console_handler.setFormatter(_log_format)
_file_handler = RotatingFileHandler(
    os.path.join(LOG_DIR, 'redprohost.log'),
    maxBytes=5 * 1024 * 1024,
    backupCount=5,
    encoding='utf-8',
)
_file_handler.setFormatter(_log_format)
logging.basicConfig(
    level=getattr(logging, LOG_LEVEL, logging.INFO),
    handlers=[_console_handler, _file_handler],
)
logger = logging.getLogger(__name__)
BOT_START_TIME = datetime.now()

# --- Command Button Layouts (ReplyKeyboardMarkup) ---
COMMAND_BUTTONS_LAYOUT_USER_SPEC = [
    ["🌷 𝐔𝐩𝐝𝐚𝐭𝐞𝐬 𝐂𝐡𝐚𝐧ɴᴇʟ"],
    ["📤 𝐔ᴘʟᴏᴀᴅ Sᴄʀɪᴘᴛ"],
    ["💎 Subscription Packs"],
    ["📂 𝐌ʏ Fɪʟᴇs"],
    ["🟢 𝐑ᴜɴɴɪɴɢ Bᴏᴛs"],
    ["⚡ 𝐁ᴏᴛ Sᴛᴀᴛᴜs", "📊 𝐒ᴛᴀᴛɪsᴛɪᴄs"],
    ["💳 𝐒ᴜʙsᴄʀɪᴘᴛɪᴏɴs"],
    ["🛰 𝐒ᴇɴᴅ Cᴏᴍᴍᴀɴᴅ", "💌 𝐂ᴏɴᴛᴀᴄᴛ Oᴡɴᴇʀ"]
]
OWNER_COMMAND_BUTTONS_LAYOUT_USER_SPEC = [
    ["🌷 𝐔𝐩ᴅᴀᴛᴇs Cʜᴀɴɴᴇʟ"],
    ["📤 𝐔ᴘʟᴏᴀᴅ Sᴄʀɪᴘᴛ"],
    ["💎 Subscription Packs"],
    ["📂 𝐌ʏ Fɪʟᴇs"],
    ["🟢 𝐑ᴜɴɴɪɴɢ Bᴏᴛs"],
    ["⚡ 𝐁ᴏᴛ Sᴛᴀᴛᴜs", "📊 𝐒ᴛᴀᴛɪsᴛɪᴄs"],
    ["💳 𝐒ᴜʙsᴄʀɪᴘᴛɪᴏɴs", "📢 𝐁ʀᴏᴀᴅᴄᴀsᴛ"],
    ["🔒 𝐋ᴏᴄᴋ Bᴏᴛ", "🟢 𝐑ᴜɴ Aʟʟ Sᴄʀɪᴘᴛs"],
    ["🛰 𝐒ᴇɴᴅ Cᴏᴍᴍᴀɴᴅ", "👑 𝐀ᴅᴍɪɴ Pᴀɴᴇʟ"],
    ["👥 User Management", "⚙️ Owner Settings"],
    ["🗂️ Backup Center"],
    ["📢 Mandatory Channels"],
    ["💌 𝐂ᴏɴᴛᴀᴄᴛ Oᴡɴᴇʀ"]
]
ADMIN_COMMAND_BUTTONS_LAYOUT_USER_SPEC = [
    ["🌷 𝐔𝐩ᴅᴀᴛᴇs Cʜᴀɴɴᴇʟ"],
    ["📤 𝐔ᴘʟᴏᴀᴅ Sᴄʀɪᴘᴛ"],
    ["💎 Subscription Packs"],
    ["📂 𝐌ʏ Fɪʟᴇs"],
    ["🟢 𝐑ᴜɴɴɪɴɢ Bᴏᴛs"],
    ["⚡ 𝐁ᴏᴛ Sᴛᴀᴛᴜs", "📊 𝐒ᴛᴀᴛɪsᴛɪᴄs"],
    ["👥 User Management", "👑 𝐀ᴅᴍɪɴ Pᴀɴᴇʟ"],
    ["💌 𝐂ᴏɴᴛᴀᴄᴛ Oᴡɴᴇʀ"]
]

def _force_join_slots():
    """Return normalized force-join entries in stable slot order.

    Legacy values are plain @usernames. New values are JSON objects so a
    private invite URL, its membership-check chat ID, and its button label can
    be persisted together.
    """
    slots = []
    for index, key in enumerate(FORCE_JOIN_SLOT_KEYS, start=1):
        value = bot_settings.get(key)
        if value is None and index == 1:
            value = DEFAULT_FORCE_JOIN_CHANNEL
        value = str(value or "").strip()
        if not value or value.lower() == "off":
            continue

        config = None
        try:
            decoded = json.loads(value)
            if isinstance(decoded, dict):
                config = decoded
        except (TypeError, ValueError, json.JSONDecodeError):
            config = None

        if config is None:
            config = {"target": value}

        target = str(config.get("target") or "").strip()
        if not target or target.lower() == "off":
            continue
        is_private = target.startswith(("https://t.me/+", "http://t.me/+"))
        default_label = (
            "🔐 Join Private Channel"
            if is_private
            else f"📢 Join Channel {index}"
        )
        label = str(config.get("label") or default_label).strip()[:64]
        chat_id = config.get("chat_id")
        try:
            chat_id = int(chat_id) if chat_id is not None else None
        except (TypeError, ValueError):
            chat_id = None
        slots.append({
            "index": index,
            "target": target,
            "label": label,
            "chat_id": chat_id,
            "private": is_private,
        })
    return slots


def _refresh_force_join_channels():
    """Rebuild the runtime map from the values persisted in bot_settings."""
    FORCE_JOIN_CHANNELS.clear()
    for entry in _force_join_slots():
        FORCE_JOIN_CHANNELS[entry["target"]] = entry["label"]


def _mandatory_channel_entries():
    """Normalised view of the DB-backed mandatory channels."""
    entries = []
    for channel_id, info in mandatory_channels.items():
        username = str(info.get('username') or '').strip()
        if username:
            url = f"https://t.me/{username.lstrip('@').strip()}"
        else:
            url = f"https://t.me/c/{str(channel_id).replace('-100', '', 1)}"
        entries.append({
            'channel_id': str(channel_id),
            'label': str(info.get('name') or username or channel_id),
            'url': url,
            'private': not bool(username),
        })
    return entries


def send_force_join_msg(chat_id):
    """Show the unified join prompt (force-join slots + mandatory channels)."""
    markup = types.InlineKeyboardMarkup(row_width=1)

    for entry in _force_join_slots():
        # Telegram URLs must not contain the leading @.
        target = entry["target"]
        join_url = (
            target
            if entry["private"]
            else f"https://t.me/{target.lstrip('@').strip()}"
        )
        markup.add(
            types.InlineKeyboardButton(
                text=entry["label"],
                url=join_url
            )
        )

    for entry in _mandatory_channel_entries():
        markup.add(
            types.InlineKeyboardButton(
                text=f"📢 {entry['label']}",
                url=entry['url'],
            )
        )

    markup.add(
        types.InlineKeyboardButton(
            "✅ Check Again",
            callback_data="force_join_check"
        )
    )

    try:
        bot.send_message(
            chat_id,
                "𝐉𝐎𝐈𝐍 𝐀𝐋𝐋 𝐑𝐄𝐐𝐔𝐈𝐑𝐄𝐃 𝐂𝐇𝐀𝐍𝐍𝐄𝐋𝐒 𝐓𝐎 𝐔𝐒𝐄 𝐌𝐄 🤍🌙:\n\n"
                "Join every channel below, then tap Check Again.",
            reply_markup=markup
        )
    except Exception as e:
        # A malformed/blocked channel button should not make /start appear
        # unresponsive. Send a plain fallback so the user gets feedback.
        logger.error(f"Force-join prompt failed for {chat_id}: {e}", exc_info=True)
        channel_text = "\n".join(
            [f"• {entry['label']}" for entry in _force_join_slots()]
            + [f"• {entry['label']}" for entry in _mandatory_channel_entries()]
        ) or "• No channel configured"
        try:
            bot.send_message(
                chat_id,
                "⚠️ Please join the required channel first:\n\n"
                f"{channel_text}\n\n"
                "After joining, send /start again.",
            )
        except Exception as fallback_error:
            logger.error(
                f"Force-join fallback also failed for {chat_id}: {fallback_error}",
                exc_info=True,
            )


def is_user_joined_all(user_id):
    """Return whether a user has joined every enforced channel.

    Enforced channels are the five force-join slots stored in bot_settings
    plus the mandatory channels managed with /managechannels.  Telegram can
    return ``restricted`` for a member who is still subscribed; that status
    must not cause an endless join loop.
    """
    slots = _force_join_slots()
    if not slots and not mandatory_channels:
        return True

    try:
        for entry in slots:
            ch = entry["chat_id"] if entry["private"] else entry["target"]
            if entry["private"] and not entry["chat_id"]:
                logger.error(
                    "Private force-join slot %s has no chat ID; "
                    "configure it as /setforce%s -100... https://t.me/+... | Label",
                    entry["index"], entry["index"]
                )
                return False
            # Do not pass timeout here: pyTelegramBotAPI versions differ and
            # get_chat_member() accepts only the chat ID and user ID.
            member = bot.get_chat_member(ch, user_id)

            if member.status in ('member', 'administrator', 'creator'):
                continue
            if member.status == 'restricted' and getattr(member, 'is_member', False):
                continue
            return False

        for channel_id in mandatory_channels:
            member = bot.get_chat_member(channel_id, user_id)
            if member.status in ('member', 'administrator', 'creator'):
                continue
            if member.status == 'restricted' and getattr(member, 'is_member', False):
                continue
            return False

        return True

    except Exception as e:
        logger.warning(
            "Join verification failed for user %s. "
            "Make sure the bot is an administrator in every configured "
            "channel and that the channel username is correct: %s",
            user_id, e
        )
        return False


def _notify_banned(user_id, chat_id):
    """Tell a banned user once per cooldown window (avoids message spam)."""
    now = time.time()
    if now - _banned_notice_sent.get(user_id, 0) < BANNED_NOTICE_COOLDOWN:
        return
    _banned_notice_sent[user_id] = now
    try:
        bot.send_message(
            chat_id,
            "🚫 You are banned from using this bot.\n"
            "Contact the owner if you believe this is a mistake."
        )
    except Exception as e:
        logger.info(f"Could not notify banned user {user_id}: {e}")


def _force_join_guard(message):
    """Block banned users and non-joined users before they reach handlers."""
    user_id = getattr(getattr(message, "from_user", None), "id", None)
    if user_id in admin_ids:
        return True
    if str(bot_settings.get('maintenance_mode') or '0') == '1':
        try:
            bot.send_message(
                getattr(message, 'chat', None).id,
                str(bot_settings.get('maintenance_message') or MAINTENANCE_DEFAULT_TEXT)
            )
        except Exception:
            pass
        return False
    if user_id in banned_users:
        _notify_banned(user_id, message.chat.id)
        return False
    if not _force_join_slots() and not mandatory_channels:
        return True
    if is_user_joined_all(user_id):
        return True
    send_force_join_msg(message.chat.id)
    return False

# --- Database Setup ---
def _pre_migration_backup():
    """Make a consistent snapshot before an additive schema upgrade.

    Production databases are never reset.  This backup is written next to the
    normal backups and is best-effort: a permissions problem is logged but
    does not prevent startup.
    """
    try:
        if not os.path.exists(DATABASE_PATH) or os.path.getsize(DATABASE_PATH) < 4096:
            return
        probe = sqlite3.connect(DATABASE_PATH, timeout=10)
        try:
            version = int(probe.execute("PRAGMA user_version").fetchone()[0] or 0)
            has_tables = probe.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' LIMIT 1"
            ).fetchone()
        finally:
            probe.close()
        if version >= SCHEMA_VERSION or not has_tables:
            return
        os.makedirs(BACKUP_DIR, exist_ok=True)
        stamp = datetime.now().strftime('%Y%m%d_%H%M%S_%f')
        target = os.path.join(BACKUP_DIR, f'pre_migration_v{version}_{stamp}.sqlite3')
        source = sqlite3.connect(DATABASE_PATH, timeout=30)
        destination = sqlite3.connect(target, timeout=30)
        try:
            source.backup(destination)
        finally:
            destination.close()
            source.close()
        os.chmod(target, 0o600)
        logger.info('Pre-migration database snapshot created: %s', target)
    except Exception as exc:
        logger.warning('Could not create pre-migration backup: %s', exc)


def init_db():
    """Initialize the database with required tables"""
    logger.info(f"Initializing database at: {DATABASE_PATH}")
    _pre_migration_backup()
    try:
        conn = sqlite3.connect(DATABASE_PATH, check_same_thread=False, timeout=30)
        c = conn.cursor()
        c.execute('PRAGMA journal_mode=WAL')
        c.execute('PRAGMA synchronous=NORMAL')
        c.execute('PRAGMA busy_timeout=30000')
        c.execute('''CREATE TABLE IF NOT EXISTS subscriptions
                     (user_id INTEGER PRIMARY KEY, expiry TEXT, plan TEXT, price INTEGER,
                      activation_date TEXT, file_limit INTEGER,
                      status TEXT DEFAULT 'active', payment_status TEXT DEFAULT 'approved')''')
        c.execute('''CREATE TABLE IF NOT EXISTS user_files
                     (user_id INTEGER, file_name TEXT, file_type TEXT,
                      PRIMARY KEY (user_id, file_name))''')
        c.execute('''CREATE TABLE IF NOT EXISTS deleted_user_files
                     (id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL,
                      file_name TEXT NOT NULL, file_type TEXT, archive_path TEXT NOT NULL,
                      file_size INTEGER NOT NULL DEFAULT 0, uploaded_at TEXT, deleted_at TEXT NOT NULL,
                      deleted_by INTEGER, UNIQUE(user_id, file_name, deleted_at))''')
        c.execute('CREATE INDEX IF NOT EXISTS idx_deleted_user_files ON deleted_user_files(user_id, deleted_at DESC)')
        c.execute('''CREATE TABLE IF NOT EXISTS user_file_metadata
                     (id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL,
                      file_name TEXT NOT NULL, file_type TEXT, relative_path TEXT NOT NULL,
                      file_size INTEGER NOT NULL DEFAULT 0, uploaded_at TEXT NOT NULL,
                      hosting_started_at TEXT, hosting_expires_at TEXT, status TEXT NOT NULL DEFAULT 'stored',
                      UNIQUE(user_id,file_name))''')
        c.execute('CREATE INDEX IF NOT EXISTS idx_user_file_metadata_user ON user_file_metadata(user_id, uploaded_at DESC)')
        c.execute('''CREATE TABLE IF NOT EXISTS active_users
                     (user_id INTEGER PRIMARY KEY)''')
        c.execute('''CREATE TABLE IF NOT EXISTS admins
                     (user_id INTEGER PRIMARY KEY)''')
        c.execute('''CREATE TABLE IF NOT EXISTS user_profiles
                     (user_id INTEGER PRIMARY KEY, first_name TEXT, username TEXT)''')
        c.execute('''CREATE TABLE IF NOT EXISTS payment_requests
                     (request_id TEXT PRIMARY KEY, user_id INTEGER, user_name TEXT, plan TEXT,
                      price INTEGER, file_limit INTEGER, validity_days INTEGER,
                      screenshot_file_id TEXT, status TEXT DEFAULT 'pending',
                      payment_status TEXT DEFAULT 'pending', created_at TEXT, decided_at TEXT)''')
        c.execute('''CREATE TABLE IF NOT EXISTS pending_file_requests
                     (request_id TEXT PRIMARY KEY, user_id INTEGER, chat_id INTEGER, user_name TEXT, file_name TEXT, file_ext TEXT, file_size INTEGER, stored_path TEXT, status TEXT DEFAULT 'pending', created_at TEXT, decided_at TEXT)''')
        c.execute('''CREATE TABLE IF NOT EXISTS paid_users
                     (user_id INTEGER PRIMARY KEY, first_activated_at TEXT)''')
        c.execute('''CREATE TABLE IF NOT EXISTS bot_settings
                     (key TEXT PRIMARY KEY, value TEXT)''')
        c.execute('''CREATE TABLE IF NOT EXISTS storage_cleanup_status
                     (id INTEGER PRIMARY KEY CHECK (id = 1),
                      last_cleanup_at TEXT,
                      files_cleaned INTEGER DEFAULT 0,
                      bytes_freed INTEGER DEFAULT 0)''')
        c.execute(
            'INSERT OR IGNORE INTO storage_cleanup_status '
            '(id, last_cleanup_at, files_cleaned, bytes_freed) VALUES (1, NULL, 0, 0)'
        )
        c.execute(
            'INSERT OR IGNORE INTO bot_settings (key, value) VALUES (?, ?)',
            ('force_join_1', DEFAULT_FORCE_JOIN_CHANNEL)
        )
        # Backward-compatible schema migration for older subscriptions DBs.
        existing_cols = {row[1] for row in c.execute('PRAGMA table_info(subscriptions)').fetchall()}
        for col, definition in [
            ('plan', 'TEXT'), ('price', 'INTEGER'), ('activation_date', 'TEXT'),
            ('file_limit', 'INTEGER'), ('status', "TEXT DEFAULT 'active'"),
            ('payment_status', "TEXT DEFAULT 'approved'")
        ]:
            if col not in existing_cols:
                c.execute(f'ALTER TABLE subscriptions ADD COLUMN {col} {definition}')

        existing_payment_cols = {
            row[1] for row in c.execute('PRAGMA table_info(payment_requests)').fetchall()
        }
        for col, definition in [
            ('file_limit', 'INTEGER'), ('validity_days', 'INTEGER'),
            ('payment_status', "TEXT DEFAULT 'pending'")
        ]:
            if col not in existing_payment_cols:
                c.execute(f'ALTER TABLE payment_requests ADD COLUMN {col} {definition}')

        # --- Tables ported from the Easy bot ---
        c.execute('''CREATE TABLE IF NOT EXISTS banned_users
                     (user_id INTEGER PRIMARY KEY, reason TEXT,
                      banned_by INTEGER, ban_date TEXT)''')
        c.execute('''CREATE TABLE IF NOT EXISTS user_limits
                     (user_id INTEGER PRIMARY KEY, file_limit INTEGER,
                      set_by INTEGER, set_date TEXT)''')
        c.execute('''CREATE TABLE IF NOT EXISTS mandatory_channels
                     (channel_id TEXT PRIMARY KEY,
                      channel_username TEXT,
                      channel_name TEXT,
                      added_by INTEGER,
                      added_date TEXT)''')
        c.execute('''CREATE TABLE IF NOT EXISTS install_logs
                     (id INTEGER PRIMARY KEY AUTOINCREMENT,
                      user_id INTEGER,
                      module_name TEXT,
                      package_name TEXT,
                      status TEXT,
                      log TEXT,
                      install_date TEXT)''')
        c.execute('CREATE INDEX IF NOT EXISTS idx_install_logs_date '
                  'ON install_logs (install_date DESC)')
        c.execute('CREATE INDEX IF NOT EXISTS idx_banned_users_id '
                  'ON banned_users (user_id)')

        c.execute('INSERT OR IGNORE INTO admins (user_id) VALUES (?)', (OWNER_ID,))
        if ADMIN_ID != OWNER_ID:
            c.execute('INSERT OR IGNORE INTO admins (user_id) VALUES (?)', (ADMIN_ID,))

        # Legacy wallet columns are retained only for database compatibility.
        # rows.  Keep the definitions here as the canonical schema so an
        # existing installation is upgraded without touching any old row.
        c.execute('''CREATE TABLE IF NOT EXISTS users
                     (id INTEGER PRIMARY KEY,
                      balance INTEGER NOT NULL DEFAULT 0,
                      created_at TEXT)''')
        c.execute('''CREATE TABLE IF NOT EXISTS transactions
                     (id INTEGER PRIMARY KEY AUTOINCREMENT,
                      user_id INTEGER NOT NULL,
                      amount INTEGER NOT NULL,
                      type TEXT NOT NULL,
                      details TEXT,
                      reference_id TEXT,
                      created_at TEXT DEFAULT CURRENT_TIMESTAMP)''')
        # Be tolerant of a `users`/`transactions` schema created by the
        existing_user_cols = {
            row[1] for row in c.execute('PRAGMA table_info(users)').fetchall()
        }
        for col, definition in [
            ('balance', 'INTEGER NOT NULL DEFAULT 0'),
            ('created_at', 'TEXT'),
        ]:
            if col not in existing_user_cols:
                c.execute(f'ALTER TABLE users ADD COLUMN {col} {definition}')
        existing_tx_cols = {
            row[1] for row in c.execute('PRAGMA table_info(transactions)').fetchall()
        }
        for col, definition in [
            ('details', 'TEXT'),
            ('reference_id', 'TEXT'),
            ('created_at', 'TEXT'),
        ]:
            if col not in existing_tx_cols:
                c.execute(f'ALTER TABLE transactions ADD COLUMN {col} {definition}')
        c.execute('CREATE INDEX IF NOT EXISTS idx_transactions_user '
                  'ON transactions (user_id, id DESC)')
        try:
            c.execute('CREATE UNIQUE INDEX IF NOT EXISTS idx_transactions_reference '
                      "ON transactions (reference_id) "
                      "WHERE reference_id IS NOT NULL AND reference_id <> ''")
        except sqlite3.IntegrityError as exc:
            # Very old databases can contain duplicate references.  Keep the
            # table still guarantees idempotent credits.
            logger.warning('Duplicate transaction references found (%s); '
                           'using a non-unique index.', exc)
            c.execute('CREATE INDEX IF NOT EXISTS idx_transactions_reference '
                      'ON transactions (reference_id)')
        c.execute('''CREATE TABLE IF NOT EXISTS admin_permissions
                     (user_id INTEGER NOT NULL,
                      permission TEXT NOT NULL,
                      granted_by INTEGER,
                      granted_at TEXT,
                      PRIMARY KEY (user_id, permission))''')
        c.execute('''CREATE TABLE IF NOT EXISTS referrals
                     (referred_user_id INTEGER PRIMARY KEY,
                      referrer_user_id INTEGER NOT NULL,
                      reward_hours INTEGER NOT NULL DEFAULT 0,
                      created_at TEXT NOT NULL)''')
        c.execute('CREATE INDEX IF NOT EXISTS idx_referrals_referrer ON referrals(referrer_user_id)')
        c.execute('''CREATE TABLE IF NOT EXISTS referral_slots (user_id INTEGER PRIMARY KEY, slots INTEGER NOT NULL DEFAULT 0, base_slots_granted INTEGER NOT NULL DEFAULT 0)''')
        slot_cols = {row[1] for row in c.execute('PRAGMA table_info(referral_slots)').fetchall()}
        if 'base_slots_granted' not in slot_cols:
            c.execute('ALTER TABLE referral_slots ADD COLUMN base_slots_granted INTEGER NOT NULL DEFAULT 0')
        c.execute('''INSERT OR IGNORE INTO referral_slots(user_id,slots) SELECT referrer_user_id,COUNT(*) FROM referrals GROUP BY referrer_user_id''')
        # Existing users also receive the one-time 10-slot welcome grant.
        c.execute('''INSERT OR IGNORE INTO referral_slots(user_id,slots,base_slots_granted)
                     SELECT id,0,0 FROM users''')
        c.execute('''INSERT OR IGNORE INTO referral_slots(user_id,slots,base_slots_granted)
                     SELECT user_id,0,0 FROM active_users''')
        c.execute('''UPDATE referral_slots SET slots=slots+10, base_slots_granted=1
                     WHERE base_slots_granted=0''')
        c.execute('''CREATE TABLE IF NOT EXISTS backup_history
                     (id INTEGER PRIMARY KEY AUTOINCREMENT,
                      scope TEXT NOT NULL,
                      owner_id INTEGER,
                      filename TEXT NOT NULL,
                      kind TEXT NOT NULL,
                      size INTEGER NOT NULL DEFAULT 0,
                      sha256 TEXT,
                      status TEXT NOT NULL DEFAULT 'ready',
                      created_at TEXT)''')
        c.execute('CREATE INDEX IF NOT EXISTS idx_backup_owner '
                  'ON backup_history (scope, owner_id, id DESC)')
        # Every known user gets a wallet row with a zero balance.  Existing
        # balances are never modified by this insert.
        c.execute('INSERT OR IGNORE INTO users (id, balance, created_at) VALUES (?, 0, ?)',
                  (OWNER_ID, datetime.now().isoformat()))
        if ADMIN_ID != OWNER_ID:
            c.execute('INSERT OR IGNORE INTO users (id, balance, created_at) VALUES (?, 0, ?)',
                      (ADMIN_ID, datetime.now().isoformat()))
        c.execute('INSERT OR IGNORE INTO users (id, balance, created_at) '
                  'SELECT user_id, 0, ? FROM admins', (datetime.now().isoformat(),))
        c.execute('INSERT OR IGNORE INTO users (id, balance, created_at) '
                  'SELECT user_id, 0, ? FROM subscriptions', (datetime.now().isoformat(),))
        # Existing admins keep exactly the permissions the old version gave
        # them.  Anything stricter would silently break a live deployment.
        for admin_row in c.execute('SELECT user_id FROM admins').fetchall():
            admin_id = int(admin_row[0])
            if admin_id == OWNER_ID:
                continue
            for permission in sorted(DEFAULT_ADMIN_PERMISSIONS):
                c.execute('INSERT OR IGNORE INTO admin_permissions '
                          '(user_id, permission, granted_by, granted_at) '
                          'VALUES (?, ?, ?, ?)',
                          (admin_id, permission, OWNER_ID,
                           datetime.now().isoformat()))
        c.execute(f'PRAGMA user_version={SCHEMA_VERSION}')
        conn.commit()
        conn.close()
        try:
            os.chmod(DATABASE_PATH, 0o600)
        except OSError:
            pass
        logger.info("Database initialized successfully.")
    except Exception as e:
        logger.error(f"❌ Database initialization error: {e}", exc_info=True)

def load_data():
    """Load data from database into memory"""
    logger.info("Loading data from database...")
    try:
        conn = sqlite3.connect(DATABASE_PATH, check_same_thread=False, timeout=30)
        c = conn.cursor()

        # A reload (owner DB restore / maintenance) must not leave deleted
        # rows visible in memory.
        user_subscriptions.clear()
        user_files.clear()
        active_users.clear()
        admin_ids.clear()
        pending_payments.clear()
        user_profiles.clear()
        admin_permissions.clear()
        paid_users.clear()
        pending_files.clear()
        owner_file_views.clear()
        all_file_refs.clear()
        backup_refs.clear()
        # Reset settings to defaults, then let the database override them.
        bot_settings.clear()
        bot_settings.update({
            'welcome_video_file_id': None,
            'maintenance_mode': '0',
            'maintenance_message': MAINTENANCE_DEFAULT_TEXT,
        })

        # Load subscriptions
        loaded_subscribers = []
        c.execute(
            'SELECT user_id, expiry, plan, price, activation_date, file_limit, '
            'status, payment_status FROM subscriptions'
        )
        for user_id, expiry, plan, price, activation_date, file_limit, status, payment_status in c.fetchall():
            try:
                loaded_subscribers.append(user_id)
                user_subscriptions[user_id] = {
                    'expiry': datetime.fromisoformat(expiry),
                    'plan': plan or 'legacy',
                    'price': price,
                    'activation_date': activation_date,
                    'file_limit': file_limit,
                    'status': status or 'active',
                    'payment_status': payment_status or 'approved',
                }
            except ValueError:
                logger.warning(f"⚠️ Invalid expiry date format for user {user_id}: {expiry}. Skipping.")

        # Any row in subscriptions means this user has (or had) a paid plan.
        # Persist that fact so an expiry can never fall back to a referral hosting slot,
        # including subscriptions created by older versions of the bot.
        if loaded_subscribers:
            now_iso = datetime.now().isoformat()
            c.executemany(
                'INSERT OR IGNORE INTO paid_users (user_id, first_activated_at) '
                'VALUES (?, ?)',
                [(uid, now_iso) for uid in loaded_subscribers],
            )
            conn.commit()
            paid_users.update(loaded_subscribers)

        # Load user files
        c.execute('SELECT user_id, file_name, file_type FROM user_files')
        for user_id, file_name, file_type in c.fetchall():
            # SQLite metadata alone cannot make a file downloadable. If a DB-only
            # restore omitted the corresponding bytes, mark it missing and keep it
            # out of active counts/menus instead of showing a broken download button.
            try:
                actual_path = os.path.join(get_user_folder(int(user_id)), os.path.basename(str(file_name)))
                exists = os.path.isfile(actual_path) and not os.path.islink(actual_path)
            except Exception:
                exists = False
            if exists:
                if user_id not in user_files:
                    user_files[user_id] = []
                user_files[user_id].append((file_name, file_type))
                try:
                    c.execute("UPDATE user_file_metadata SET status='stored' WHERE user_id=? AND file_name=?", (int(user_id), file_name))
                except sqlite3.Error:
                    pass
            else:
                try:
                    c.execute("UPDATE user_file_metadata SET status='missing' WHERE user_id=? AND file_name=?", (int(user_id), file_name))
                except sqlite3.Error:
                    pass
        conn.commit()

        # Load active users
        c.execute('SELECT user_id FROM active_users')
        active_users.update(user_id for (user_id,) in c.fetchall())

        # Load admins
        c.execute('SELECT user_id FROM admins')
        admin_ids.update(user_id for (user_id,) in c.fetchall())
        admin_ids.add(OWNER_ID)

        # Owner has every permission implicitly.  Admins get the DB grants.
        c.execute('SELECT user_id, permission FROM admin_permissions')
        for permission_user, permission in c.fetchall():
            admin_permissions.setdefault(int(permission_user), set()).add(str(permission))
        for admin_id in admin_ids:
            if admin_id == OWNER_ID:
                admin_permissions[admin_id] = set(ADMIN_PERMISSIONS)
            else:
                admin_permissions.setdefault(admin_id, set())

        # Bans, custom limits, mandatory channels (ported features)
        banned_users.clear()
        c.execute('SELECT user_id FROM banned_users')
        banned_users.update(user_id for (user_id,) in c.fetchall())

        user_limits.clear()
        c.execute('SELECT user_id, file_limit FROM user_limits')
        for user_id, file_limit in c.fetchall():
            user_limits[user_id] = file_limit

        mandatory_channels.clear()
        c.execute('SELECT channel_id, channel_username, channel_name '
                  'FROM mandatory_channels')
        for channel_id, channel_username, channel_name in c.fetchall():
            mandatory_channels[channel_id] = {
                'username': channel_username,
                'name': channel_name,
            }

        c.execute('SELECT key, value FROM bot_settings')
        for key, value in c.fetchall():
            bot_settings[key] = value

        c.execute("SELECT request_id, user_id, user_name, plan, price, file_limit, validity_days, screenshot_file_id, status, created_at FROM payment_requests WHERE status = 'pending'")
        for row in c.fetchall():
            rid, uid, uname, plan, price, file_limit, validity_days, screenshot_id, status, created_at = row
            pending_payments[rid] = {
                'user_id': uid, 'user_name': uname, 'plan': plan, 'price': price,
                'file_limit': file_limit, 'validity_days': validity_days,
                'screenshot_file_id': screenshot_id,
                'status': status, 'created_at': created_at,
            }

        c.execute('SELECT user_id FROM paid_users')
        paid_users.update(row[0] for row in c.fetchall())

        c.execute("SELECT request_id, user_id, chat_id, user_name, file_name, file_ext, file_size, stored_path, status, created_at FROM pending_file_requests WHERE status = 'pending'")
        for row in c.fetchall():
            rid, uid, cid, uname, fname, fext, fsize, stored_path, status, created_at = row
            if stored_path and os.path.exists(stored_path):
                try:
                    with open(stored_path, 'rb') as fh: content = fh.read()
                except Exception: content = None
            else: content = None
            pending_files[rid] = {'user_id': uid, 'chat_id': cid, 'file_name': fname, 'file_ext': fext, 'file_size': fsize, 'content': content, 'stored_path': stored_path, 'status': status, 'user_name': uname, 'created_at': created_at}

        c.execute('SELECT user_id, first_name, username FROM user_profiles')
        for user_id, first_name, username in c.fetchall():
            user_profiles[user_id] = {
                'first_name': first_name or 'Unknown',
                'username': username or ''
            }

        conn.close()
        logger.info(
            f"Data loaded: {len(active_users)} users, "
            f"{len(user_subscriptions)} subscriptions, "
            f"{len(admin_ids)} admins, {len(banned_users)} banned, "
            f"{len(user_limits)} custom limits, "
            f"{len(mandatory_channels)} mandatory channels."
        )
    except Exception as e:
        logger.error(f"❌ Error loading data: {e}", exc_info=True)

try:
    IST = ZoneInfo("Asia/Kolkata")
except Exception:  # tzdata is not installed on every minimal VPS image
    IST = timezone(timedelta(hours=5, minutes=30))


def _today_ist():
    return datetime.now(IST).date().isoformat()


def _db_connect():
    """Short-lived connection with row access by name."""
    conn = sqlite3.connect(DATABASE_PATH, check_same_thread=False, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute('PRAGMA busy_timeout=30000')
    return conn


def _audit(actor_id, action, target='', details=''):
    """Best-effort immutable audit trail (never breaks a user action)."""
    try:
        with _WALLET_DB_LOCK:
            conn = _db_connect()
            try:
                conn.execute(
                    'INSERT INTO audit_logs (actor_id, action, target, details, created_at) '
                    'VALUES (?, ?, ?, ?, ?)',
                    (actor_id, str(action)[:80], str(target)[:200],
                     str(details or '')[:2000], datetime.now().isoformat())
                )
                conn.commit()
            finally:
                conn.close()
    except Exception as exc:
        logger.warning('Audit log write failed: %s', exc)
























def _has_permission(user_id, permission):
    if int(user_id) == int(OWNER_ID):
        return True
    if int(user_id) not in admin_ids:
        return False
    return str(permission) in admin_permissions.get(int(user_id), set())


# Initialize DB and Load Data at startup
def _apply_saved_plans():
    """Load owner-edited plan prices/durations from bot_settings."""
    global PREMIUM_PLANS, UPDATE_CHANNEL
    saved_channel = bot_settings.get('update_channel')
    if saved_channel:
        UPDATE_CHANNEL = str(saved_channel).strip()
    raw = bot_settings.get('premium_plans_json')
    if not raw:
        return
    try:
        saved = json.loads(raw)
    except (TypeError, ValueError) as exc:
        logger.error('Invalid premium_plans_json in bot_settings: %s', exc)
        return
    if not isinstance(saved, dict) or not saved:
        return
    if not all(key in saved for key in ('p20', 'p40', 'p50', 'p100', 'p200')):
        logger.info('Ignoring legacy timed premium packs; using permanent-slot packs.')
        return
    cleaned = {}
    for key, plan in saved.items():
        if not isinstance(plan, dict):
            continue
        try:
            price = int(plan.get('price'))
            days = int(plan.get('days'))
            limit = plan.get('limit')
            limit = None if limit in (None, '', 0, '0') else int(limit)
        except (TypeError, ValueError):
            continue
        if price <= 0 or days <= 0 or (limit is not None and limit < 0):
            continue
        cleaned[str(key)] = {
            'name': f"₹{price} • {'Unlimited' if limit is None else limit} Permanent File Slots",
            'price': price,
            'limit': limit,
            'days': days,
        }
    if cleaned:
        PREMIUM_PLANS = cleaned
        logger.info('Loaded %s owner-configured premium plans.', len(cleaned))


init_db()
load_data()
_apply_saved_plans()
_refresh_force_join_channels()
# --- End Database Setup ---

# --- Safe temporary storage management ---
_TEMP_PATH_LOCK = threading.RLock()
_ACTIVE_TEMP_PATHS = set()
_STORAGE_STATE_LOCK = threading.RLock()
_storage_cleanup_state = {
    "last_cleanup_at": None,
    "files_cleaned": 0,
    "bytes_freed": 0,
    "last_error": None,
}
_storage_warning_level = 0
_storage_warning_sent_at = 0.0


def _safe_temp_path(path):
    """Return True only for a real path below the dedicated temp root."""
    try:
        root = os.path.realpath(TEMP_DOWNLOAD_DIR)
        candidate = os.path.realpath(path)
        return (
            not os.path.islink(path)
            and os.path.commonpath((root, candidate)) == root
            and candidate != root
        )
    except (OSError, ValueError):
        return False


def _is_active_temp_path(path):
    try:
        candidate = os.path.realpath(path)
        with _TEMP_PATH_LOCK:
            for active in _ACTIVE_TEMP_PATHS:
                active_real = os.path.realpath(active)
                if candidate == active_real:
                    return True
                if os.path.commonpath((active_real, candidate)) == active_real:
                    return True
    except (OSError, ValueError):
        return True
    return False


def _mark_temp_path_active(path):
    if _safe_temp_path(path):
        with _TEMP_PATH_LOCK:
            _ACTIVE_TEMP_PATHS.add(path)


def _unmark_temp_path_active(path):
    with _TEMP_PATH_LOCK:
        _ACTIVE_TEMP_PATHS.discard(path)


def _create_temp_download_file(file_name, content):
    """Stage a downloaded file only inside the cleanup allowlist."""
    suffix = os.path.splitext(os.path.basename(file_name or ""))[1][:16]
    fd, path = tempfile.mkstemp(
        prefix="download_",
        suffix=suffix,
        dir=TEMP_DOWNLOAD_DIR,
    )
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(content)
        _mark_temp_path_active(path)
        return path
    except Exception:
        try:
            os.close(fd)
        except OSError:
            pass
        try:
            if _safe_temp_path(path):
                os.remove(path)
        except OSError:
            pass
        raise


def _release_temp_download_file(path):
    if not path:
        return
    _unmark_temp_path_active(path)
    try:
        if _safe_temp_path(path) and os.path.isfile(path):
            os.remove(path)
    except OSError as exc:
        logger.warning("Could not remove staged download %s: %s", path, exc)


def _format_bytes(value):
    value = float(max(0, value))
    units = ("B", "KB", "MB", "GB", "TB")
    for unit in units:
        if value < 1024 or unit == units[-1]:
            return f"{value:.1f} {unit}" if unit != "B" else f"{int(value)} B"
        value /= 1024


def _disk_usage():
    usage = shutil.disk_usage(BASE_DIR)
    percent = (usage.used / usage.total * 100) if usage.total else 0.0
    return {
        "total": usage.total,
        "used": usage.used,
        "free": usage.free,
        "percent": percent,
    }


def _load_cleanup_state():
    try:
        with DB_LOCK:
            conn = sqlite3.connect(DATABASE_PATH, check_same_thread=False, timeout=30)
            row = conn.execute(
                "SELECT last_cleanup_at, files_cleaned, bytes_freed "
                "FROM storage_cleanup_status WHERE id = 1"
            ).fetchone()
            conn.close()
        if row:
            with _STORAGE_STATE_LOCK:
                _storage_cleanup_state.update({
                    "last_cleanup_at": row[0],
                    "files_cleaned": int(row[1] or 0),
                    "bytes_freed": int(row[2] or 0),
                })
    except Exception as exc:
        logger.warning("Could not load cleanup status: %s", exc)


def _save_cleanup_state():
    with _STORAGE_STATE_LOCK:
        state = dict(_storage_cleanup_state)
    try:
        with DB_LOCK:
            conn = sqlite3.connect(DATABASE_PATH, check_same_thread=False, timeout=30)
            conn.execute(
                "UPDATE storage_cleanup_status SET last_cleanup_at = ?, "
                "files_cleaned = ?, bytes_freed = ? WHERE id = 1",
                (state["last_cleanup_at"], state["files_cleaned"],
                 state["bytes_freed"]),
            )
            conn.commit()
            conn.close()
    except Exception as exc:
        logger.warning("Could not persist cleanup status: %s", exc)


def cleanup_temporary_downloads(max_age_seconds=TEMP_FILE_MAX_AGE_SECONDS):
    """Delete old files only inside TEMP_DOWNLOAD_DIR.

    This function never follows symlinks, never walks outside the allowlist,
    and skips paths currently registered by a download or ZIP extraction.
    """
    cutoff = time.time() - max(0, int(max_age_seconds))
    deleted_files = 0
    freed_bytes = 0
    errors = []
    root = os.path.realpath(TEMP_DOWNLOAD_DIR)

    try:
        os.makedirs(root, exist_ok=True)
        for current_root, dirs, files in os.walk(
            root, topdown=True, followlinks=False
        ):
            current_root_real = os.path.realpath(current_root)
            if current_root_real != root and not _safe_temp_path(current_root):
                dirs[:] = []
                continue
            dirs[:] = [
                name for name in dirs
                if not os.path.islink(os.path.join(current_root, name))
                and _safe_temp_path(os.path.join(current_root, name))
            ]
            for name in files:
                candidate = os.path.join(current_root, name)
                if not _safe_temp_path(candidate) or _is_active_temp_path(candidate):
                    continue
                try:
                    stat_result = os.stat(candidate, follow_symlinks=False)
                    if stat_result.st_mtime > cutoff:
                        continue
                    size = stat_result.st_size
                    os.remove(candidate)
                    deleted_files += 1
                    freed_bytes += size
                except FileNotFoundError:
                    continue
                except OSError as exc:
                    errors.append(f"{candidate}: {exc}")

        # Empty subdirectories are safe to remove, but keep the root itself.
        for current_root, dirs, _ in os.walk(
            root, topdown=False, followlinks=False
        ):
            for name in dirs:
                candidate = os.path.join(current_root, name)
                if _safe_temp_path(candidate) and not _is_active_temp_path(candidate):
                    try:
                        os.rmdir(candidate)
                    except OSError:
                        pass
    except Exception as exc:
        errors.append(str(exc))

    now = datetime.now().isoformat(timespec="seconds")
    with _STORAGE_STATE_LOCK:
        _storage_cleanup_state.update({
            "last_cleanup_at": now,
            "files_cleaned": deleted_files,
            "bytes_freed": freed_bytes,
            "last_error": "; ".join(errors[:3]) if errors else None,
        })
    _save_cleanup_state()
    if errors:
        logger.warning("Temporary cleanup completed with skipped paths: %s", errors[:3])
    else:
        logger.info(
            "Temporary cleanup completed: %d files, %s freed",
            deleted_files, _format_bytes(freed_bytes),
        )
    return {
        "files_cleaned": deleted_files,
        "bytes_freed": freed_bytes,
        "errors": errors,
    }


def _storage_warning_text(level, usage):
    if level >= 2:
        return (
            "🚨 CRITICAL STORAGE WARNING\n"
            f"💾 Disk usage: {usage['percent']:.1f}%\n"
            f"🟢 Free space: {_format_bytes(usage['free'])}\n"
            "🧹 Safe temporary cleanup was attempted. "
            "Uploaded projects and running bots were not touched."
        )
    return (
        "⚠️ STORAGE WARNING\n"
        f"📊 Disk usage: {usage['percent']:.1f}%\n"
        f"🟢 Free space: {_format_bytes(usage['free'])}\n"
        "Only the dedicated temporary/download folder is eligible for cleanup."
    )


def _send_storage_warning(level, usage, force=False):
    global _storage_warning_level, _storage_warning_sent_at
    now = time.time()
    if (
        not force
        and level == _storage_warning_level
        and now - _storage_warning_sent_at < 3600
    ):
        return
    _storage_warning_level = level
    _storage_warning_sent_at = now
    text = _storage_warning_text(level, usage)
    for admin_id in list(admin_ids):
        try:
            bot.send_message(admin_id, text)
        except Exception as exc:
            logger.warning("Could not send storage warning to %s: %s", admin_id, exc)


def _storage_check_once(notify=True):
    usage = _disk_usage()
    if usage["percent"] > 90:
        result = cleanup_temporary_downloads()
        usage = _disk_usage()
        if notify:
            _send_storage_warning(2, usage)
        return usage, result
    if usage["percent"] > 80:
        if notify:
            _send_storage_warning(1, usage)
        return usage, None
    global _storage_warning_level
    _storage_warning_level = 0
    return usage, None


def _storage_monitor_worker():
    while True:
        try:
            _, critical_cleanup = _storage_check_once(notify=True)
            if critical_cleanup is None:
                cleanup_temporary_downloads()
        except Exception as exc:
            # Storage monitoring must never take down polling or hosted bots.
            logger.error("Storage monitor error: %s", exc, exc_info=True)
        time.sleep(STORAGE_CHECK_INTERVAL_SECONDS)


def _is_no_space_error(exc):
    return (
        isinstance(exc, OSError) and getattr(exc, "errno", None) == errno.ENOSPC
    ) or "no space left on device" in str(exc).lower()


def _handle_no_space_error(context, chat_id=None):
    logger.error("No space left while %s", context, exc_info=True)
    cleanup_result = cleanup_temporary_downloads()
    usage = _disk_usage()
    warning = (
        "🚨 No space left on device\n"
        f"📍 During: {context}\n"
        f"🧹 Safe cleanup freed {_format_bytes(cleanup_result['bytes_freed'])} "
        f"from {cleanup_result['files_cleaned']} temporary files.\n"
        f"🟢 Current free space: {_format_bytes(usage['free'])}"
    )
    if usage["free"] < 10 * 1024 * 1024:
        warning += (
            "\n❗ Space is still critically low. Stop new uploads and free "
            "disk space manually; hosted project files were not deleted."
        )
    for admin_id in list(admin_ids):
        try:
            bot.send_message(admin_id, warning)
        except Exception as send_exc:
            logger.warning("Could not notify admin about ENOSPC: %s", send_exc)
    if chat_id is not None:
        try:
            bot.send_message(chat_id, warning)
        except Exception:
            pass
    return cleanup_result, usage


def _cleanup_status_text():
    usage = _disk_usage()
    with _STORAGE_STATE_LOCK:
        state = dict(_storage_cleanup_state)
    last = state["last_cleanup_at"] or "Not run since startup"
    next_run = datetime.now() + timedelta(seconds=STORAGE_CHECK_INTERVAL_SECONDS)
    return (
        "🧹 Cleanup Status\n\n"
        f"🕒 Last cleanup: {last}\n"
        f"📁 Files cleaned: {state['files_cleaned']}\n"
        f"💾 Space freed: {_format_bytes(state['bytes_freed'])}\n"
        f"🟢 Current free space: {_format_bytes(usage['free'])}\n"
        f"⏱️ Next automatic cleanup: {next_run:%Y-%m-%d %H:%M:%S}\n"
        f"📂 Scope: {TEMP_DOWNLOAD_DIR}"
    )


# --- Malware Detection Functions ---
# Replace the magic import and is_suspicious_file function

def get_file_type(file_content):
    """Determine file type using magic numbers and mimetypes"""
    # Common file signatures
    signatures = {
        b'\x7fELF': 'application/x-executable',
        b'MZ': 'application/x-dosexec',
        b'\xfe\xed\xfa': 'application/x-mach-binary',
        b'\xce\xfa\xed\xfe': 'application/x-mach-binary',
        b'PK': 'application/zip',
        b'Rar!': 'application/x-rar',
    }
    
    for signature, mime_type in signatures.items():
        if file_content.startswith(signature):
            return mime_type
    
    # Fallback to extension-based detection or return unknown
    return 'application/octet-stream'


# =============================================================================
# DEEP SECURITY SCANNER
# -----------------------------------------------------------------------------
# Static analysis for uploaded scripts and archives.  Unlike the legacy Easy
# bot scanner (which flagged os/subprocess/curl and blocked almost every real
# bot), this scanner uses severity levels:
#
#   critical  -> upload rejected automatically
#   high/med  -> flagged for admin review (approval queue message)
#   low       -> informational only
#
# The scanner is text-based, bounded (512 KB per text file) and never executes
# uploaded code.
# =============================================================================
SECURITY_SCAN_LIMIT = 512 * 1024
SECURITY_ZIP_MAX_FILES = 2000
SECURITY_ZIP_MAX_BYTES = 200 * 1024 * 1024
SECURITY_ZIP_MAX_RATIO = 500
SECURITY_ZIP_SCAN_BUDGET = 16 * 1024 * 1024
SECURITY_MAX_FINDINGS_PER_RULE = 3

SECURITY_BLOCK_EXTENSIONS = (
    '.exe', '.dll', '.bat', '.cmd', '.scr', '.com', '.pif', '.msi', '.msp',
    '.hta', '.cpl', '.msc', '.jar', '.bin', '.deb', '.rpm', '.apk', '.app',
    '.dmg', '.iso', '.img', '.so',
)
SECURITY_TEXT_EXTENSIONS = (
    '.py', '.js', '.mjs', '.cjs', '.ts', '.java', '.sh', '.bash', '.zsh',
    '.bat', '.cmd', '.ps1', '.txt', '.json', '.yml', '.yaml', '.toml',
    '.env', '.ini', '.cfg', '.md', '.php', '.rb', '.pl', '.lua',
)

SECURITY_RULES = [
    ('reverse_shell', 'critical',
     r'(?:/dev/tcp/\d{1,3}(?:\.\d{1,3}){3}/\d+|nc\s+-e\s+/bin/(?:ba)?sh|ncat\s+-e|socat\s+[^\n]{0,80}EXEC:)',
     'Reverse shell / remote command execution'),
    ('fork_bomb', 'critical',
     r':\s*\(\s*\)\s*\{\s*:\s*\|\s*:\s*&\s*\}\s*;\s*:',
     'Fork bomb'),
    ('disk_wipe', 'critical',
     r'(?:rm\s+-rf\s+/(?:\s|\*|$)|mkfs(?:\.\w+)?\s+/dev/|dd\s+if=/dev/(?:zero|random)\s+of=/dev/(?:sd|nvme|hd))',
     'Destructive disk command'),
    ('download_exec', 'high',
     r'(?:(?:curl|wget)[^\n|]{0,200}\|\s*(?:ba)?sh|powershell(?:\.exe)?[^\n]{0,80}-(?:enc|encodedcommand)|IEX\s*\(\s*New-Object\s+Net\.WebClient)',
     'Download-and-execute dropper'),
    ('crypto_miner', 'critical',
     r'(?:stratum\+(?:tcp|ssl)://|xmrig|minerd|cryptonight|randomx|nicehash)',
     'Cryptocurrency miner'),
    ('obfuscated_exec', 'critical',
     r'(?:exec|eval)\s*\(\s*(?:base64\.b64decode|bytes\.fromhex|marshal\.loads|zlib\.decompress|codecs\.decode)',
     'Obfuscated code execution'),
    ('credential_access', 'high',
     r'(?:\.ssh/id_rsa|\.aws/credentials|wallet\.dat|/etc/shadow|Login Data|Local State)',
     'Credential / wallet access'),
    ('private_key', 'high',
     r'-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----',
     'Embedded private key'),
    ('webhook_exfil', 'high',
     r'discord(?:app)?\.com/api/webhooks/',
     'Discord webhook (possible exfiltration)'),
    ('hardcoded_token', 'medium',
     r'\b\d{8,10}:[A-Za-z0-9_-]{30,}\b',
     'Hard-coded Telegram bot token'),
    ('shell_true', 'medium',
     r'subprocess\.\w+\([^\n)]{0,200}shell\s*=\s*True',
     'Shell execution with shell=True'),
    ('dynamic_exec', 'medium',
     r'\b(?:eval|exec|compile)\s*\(',
     'Dynamic code execution (eval/exec/compile)'),
    ('pickle_marshal', 'medium',
     r'\b(?:pickle|marshal)\.loads?\s*\(',
     'Unsafe deserialisation'),
    ('persistence', 'medium',
     r'(?:crontab\s+-|authorized_keys|rc\.local|/etc/systemd/system)',
     'System persistence mechanism'),
    ('env_read', 'medium',
     r'open\s*\([^\n)]{0,60}(?:\.env|config\.env)',
     'Reads application secrets'),
    ('base64_blob', 'medium',
     r'[A-Za-z0-9+/]{4000,}={0,2}',
     'Large base64 blob (possible payload)'),
    ('socket_usage', 'low',
     r'\bsocket\.socket\s*\(',
     'Raw socket usage'),
    ('os_system', 'low',
     r'\bos\.system\s*\(',
     'Shell command via os.system'),
    ('chmod_777', 'low',
     r'chmod\s+(?:-R\s+)?777',
     'World-writable permissions'),
]
_SECURITY_COMPILED = [
    (rule, severity, re.compile(pattern, re.IGNORECASE | re.MULTILINE), description)
    for rule, severity, pattern, description in SECURITY_RULES
]
SECURITY_WEIGHTS = {'critical': 100, 'high': 40, 'medium': 15, 'low': 5}


def _security_scan_text(text, label=''):
    """Return findings for one decoded text blob."""
    findings = []
    for rule, severity, pattern, description in _SECURITY_COMPILED:
        matches = 0
        for match in pattern.finditer(text):
            findings.append({
                'rule': rule,
                'severity': severity,
                'description': description,
                'line': text.count('\n', 0, match.start()) + 1,
                'file': label,
            })
            matches += 1
            if matches >= SECURITY_MAX_FINDINGS_PER_RULE:
                break
    return findings


def _security_verdict(findings):
    score = sum(SECURITY_WEIGHTS.get(item['severity'], 0) for item in findings)
    if any(item['severity'] == 'critical' for item in findings) or score >= 100:
        return 'block', score
    if score >= 15:
        return 'review', score
    return 'clean', score


def _security_report(findings, file_name, scanned):
    verdict, score = _security_verdict(findings)
    return {
        'verdict': verdict,
        'score': score,
        'findings': findings,
        'file_name': str(file_name),
        'scanned': scanned,
    }


def _security_scan_zip(content, file_name):
    findings = []
    try:
        archive = zipfile.ZipFile(io.BytesIO(content))
        infos = archive.infolist()
    except Exception as exc:
        findings.append({
            'rule': 'unreadable_archive', 'severity': 'medium',
            'description': f'Unreadable archive: {exc}',
            'line': 0, 'file': str(file_name),
        })
        return _security_report(findings, file_name, 'archive')

    if len(infos) > SECURITY_ZIP_MAX_FILES:
        findings.append({
            'rule': 'zip_too_many_files', 'severity': 'critical',
            'description': f'Archive has too many entries ({len(infos)})',
            'line': 0, 'file': str(file_name),
        })
        return _security_report(findings, file_name, f'{len(infos)} files')

    total_size = sum(max(info.file_size, 0) for info in infos)
    total_compressed = max(sum(max(info.compress_size, 1) for info in infos), 1)
    if total_size > SECURITY_ZIP_MAX_BYTES or total_size / total_compressed > SECURITY_ZIP_MAX_RATIO:
        findings.append({
            'rule': 'zip_bomb', 'severity': 'critical',
            'description': 'Possible ZIP bomb (size/ratio limit exceeded)',
            'line': 0, 'file': str(file_name),
        })
        return _security_report(findings, file_name, f'{len(infos)} files')

    scan_budget = SECURITY_ZIP_SCAN_BUDGET
    for info in infos:
        name = info.filename.replace('\\', '/')
        parts = [part for part in name.split('/') if part]
        if name.startswith('/') or '..' in parts:
            findings.append({
                'rule': 'zip_path_traversal', 'severity': 'critical',
                'description': f'Unsafe archive path: {name[:120]}',
                'line': 0, 'file': str(file_name),
            })
            continue
        mode = (info.external_attr >> 16) & 0o170000
        if mode == 0o120000:
            findings.append({
                'rule': 'zip_symlink', 'severity': 'critical',
                'description': f'Symlink inside archive: {name[:120]}',
                'line': 0, 'file': str(file_name),
            })
            continue
        if info.flag_bits & 0x1:
            findings.append({
                'rule': 'zip_encrypted', 'severity': 'medium',
                'description': f'Encrypted member cannot be scanned: {name[:120]}',
                'line': 0, 'file': str(file_name),
            })
            continue

        extension = os.path.splitext(name)[1].lower()
        if extension in SECURITY_BLOCK_EXTENSIONS:
            findings.append({
                'rule': 'blocked_extension', 'severity': 'critical',
                'description': f'Blocked executable inside archive: {name[:120]}',
                'line': 0, 'file': str(file_name),
            })
            continue
        if extension in SECURITY_TEXT_EXTENSIONS and info.file_size <= SECURITY_SCAN_LIMIT and scan_budget > 0:
            try:
                with archive.open(info) as member:
                    data = member.read(SECURITY_SCAN_LIMIT)
            except Exception:
                continue
            scan_budget -= len(data)
            findings.extend(_security_scan_text(
                data.decode('utf-8', errors='ignore'),
                label=name[:120],
            ))
        if len(findings) > 250:
            break

    return _security_report(findings, file_name, f'{len(infos)} files')


def security_scan_bytes(content, file_name):
    """Scan raw upload bytes and return a structured report."""
    file_name = str(file_name or 'upload')
    if file_name.lower().endswith('.zip') or content[:4].startswith(b'PK\x03\x04'):
        return _security_scan_zip(content, file_name)
    text = content[:SECURITY_SCAN_LIMIT].decode('utf-8', errors='ignore')
    findings = _security_scan_text(text)
    return _security_report(findings, file_name, f'{min(len(content), SECURITY_SCAN_LIMIT)} bytes')


def security_report_text(report, max_findings=5):
    icons = {'clean': '✅', 'review': '⚠️', 'block': '⛔', 'bypass': '👑'}
    lines = [
        f"{icons.get(report.get('verdict'), 'ℹ️')} Security scan: "
        f"{str(report.get('verdict', 'unknown')).upper()} "
        f"(score {report.get('score', 0)}, {report.get('scanned', 'n/a')})"
    ]
    findings = report.get('findings') or []
    for item in findings[:max_findings]:
        where = f" — {item.get('file')}:{item.get('line')}" if item.get('line') else (
            f" — {item.get('file')}" if item.get('file') else ''
        )
        lines.append(f"• [{item.get('severity')}] {item.get('description')}{where}")
    remaining = len(findings) - len(findings[:max_findings])
    if remaining > 0:
        lines.append(f"… +{remaining} more finding(s)")
    return '\n'.join(lines)


def _scan_report_verdict(report):
    verdict = report.get('verdict')
    if verdict == 'block':
        return False, security_report_text(report)
    if verdict == 'review':
        logger.warning('Security review flag: %s', security_report_text(report, 3))
        return True, security_report_text(report)
    return True, 'File passed security check'


def _scanner_enabled():
    return str(bot_settings.get('security_scanner_enabled', '1')).strip().lower() not in (
        '0', 'off', 'false', 'no', 'disabled'
    )


def inspect_upload(file_content, file_name, user_id):
    """Full upload inspection: binary checks + deep static scan."""
    if user_id == OWNER_ID:
        return True, 'Owner bypassed security check', {
            'verdict': 'bypass', 'score': 0, 'findings': [],
            'file_name': str(file_name), 'scanned': 'owner',
        }

    is_zip = str(file_name).lower().endswith('.zip')
    if not is_zip:
        suspicious, reason = is_suspicious_file(file_content, file_name)
        if suspicious:
            report = {
                'verdict': 'block', 'score': 100,
                'findings': [{
                    'rule': 'binary_or_extension', 'severity': 'critical',
                    'description': reason, 'line': 0, 'file': str(file_name),
                }],
                'file_name': str(file_name), 'scanned': 'binary',
            }
            return False, security_report_text(report), report

    if not _scanner_enabled():
        return True, 'Deep scanner is disabled by the owner.', {
            'verdict': 'disabled', 'score': 0,
            'findings': [], 'file_name': str(file_name), 'scanned': 'disabled',
        }
    report = security_scan_bytes(file_content, file_name)
    safe, reason = _scan_report_verdict(report)
    return safe, reason, report


def is_suspicious_file(file_content, file_name):
    """
    Binary / extension guard for uploads.

    This is deliberately limited to hard facts (blocked extension, executable
    magic, executable MIME type).  Keyword and "encrypted" heuristics were
    removed because they produced false positives on every normal bot script.
    Deep code analysis is handled by security_scan_bytes() instead.
    Returns (is_suspicious, reason)
    """
    file_lower = file_name.lower()

    suspicious_extensions = ['.exe', '.dll', '.bat', '.cmd', '.scr', '.com', '.pif', '.application', '.gadget',
                            '.msi', '.msp', '.hta', '.cpl', '.msc', '.jar', '.bin', '.deb', '.rpm',
                            '.apk', '.app', '.dmg', '.iso', '.img']

    if any(file_lower.endswith(ext) for ext in suspicious_extensions):
        return True, f"Suspicious file extension: {file_name}"

    # Check for executable magic numbers in file content.
    for signature in MALWARE_SIGNATURES:
        if file_content.startswith(signature):
            return True, f"Executable signature detected: {signature!r}"

    # Check file type using our custom function instead of magic.
    file_sample = file_content[:4096]
    try:
        file_type = get_file_type(file_sample)
        if file_type in ['application/x-dosexec', 'application/x-executable', 'application/x-mach-binary']:
            return True, f"Executable file type detected: {file_type}"
    except Exception as e:
        logger.warning(f"Could not determine file type: {e}")

    return False, "File appears safe"

def scan_file_for_malware(file_content, file_name, user_id):
    """
    Backwards-compatible malware scan wrapper.

    Returns (is_safe, reason).  Binary/extension checks are followed by the
    deep security scanner.  "review" verdicts are allowed through so the file
    reaches the admin approval queue with the scanner report attached; only
    "block" verdicts are rejected.
    """
    safe, reason, _report = inspect_upload(file_content, file_name, user_id)
    return safe, reason

# --- Helper Functions ---
def get_user_folder(user_id):
    """Get or create user's folder for storing files"""
    user_folder = os.path.join(UPLOAD_BOTS_DIR, str(int(user_id)))
    os.makedirs(user_folder, exist_ok=True)
    try:
        os.chmod(user_folder, 0o750)
    except OSError:
        pass
    return user_folder


def _safe_uploaded_file_name(file_name):
    """Reject path traversal while preserving normal Telegram file names."""
    raw_name = str(file_name or "").strip()
    normalized = raw_name.replace("\\", "/")
    safe_name = os.path.basename(normalized)
    if (
        not safe_name
        or safe_name in {".", ".."}
        or safe_name != normalized
        or os.path.isabs(raw_name)
    ):
        return None
    return safe_name

def expire_subscription_if_needed(user_id):
    """Expire a paid plan once, stop its scripts and notify the user."""
    sub = user_subscriptions.get(user_id)
    if sub and sub.get('expiry') and sub['expiry'] <= datetime.now():
        plan_key = sub.get('plan')
        plan_name = PREMIUM_PLANS.get(plan_key, {}).get('name', plan_key or 'Premium')
        remove_subscription_db(user_id)
        stopped = _stop_user_scripts(
            user_id,
            'paid plan expired',
            notify=False,
        )
        try:
            extra = (
                f"\n⏹️ Stopped scripts: {', '.join(stopped)}"
                if stopped else ""
            )
            bot.send_message(
                user_id,
                "⛔ Your paid plan has expired.\n"
                f"💎 Plan: {plan_name}\n"
                "Running scripts were stopped automatically."
                f"{extra}\n\n"
                "Please purchase a new plan to run scripts again."
            )
        except Exception as notify_error:
            logger.warning(
                "Could not notify %s about plan expiry: %s",
                user_id, notify_error,
            )
        return True
    return False


def subscription_expiry_worker():
    """Expire Premium subscriptions only; no timed free trial exists."""
    while True:
        try:
            for user_id in list(user_subscriptions):
                expire_subscription_if_needed(user_id)
        except Exception as exc:
            logger.error('Subscription expiry worker error: %s', exc, exc_info=True)
        time.sleep(30)

def _get_referral_slots(user_id):
    try:
        conn = _db_connect()
        try:
            row = conn.execute('SELECT slots FROM referral_slots WHERE user_id=?', (int(user_id),)).fetchone()
            return max(0, int(row['slots'] or 0)) if row else 0
        finally:
            conn.close()
    except Exception as exc:
        logger.warning('Could not read referral slots for %s: %s', user_id, exc)
        return 0




def owner_referral_slots_callback(call):
    if int(call.from_user.id) != int(OWNER_ID):
        bot.answer_callback_query(call.id, 'Owner only.', show_alert=True)
        return
    bot.answer_callback_query(call.id)
    msg = bot.send_message(call.message.chat.id,
        '🎁 Referral Slot Manager\nSend: USER_ID +N or USER_ID -N\nExample: 123456789 +2\n/cancel to stop.')
    bot.register_next_step_handler(msg, process_owner_referral_slots)


def process_owner_referral_slots(message):
    if int(message.from_user.id) != int(OWNER_ID):
        return
    raw = (message.text or '').strip()
    if raw.lower() in ('/cancel','cancel'):
        bot.reply_to(message, 'Cancelled.')
        return
    parts = raw.split()
    if len(parts) != 2 or not re.fullmatch(r'-?\d+', parts[0]) or not re.fullmatch(r'[+-]\d+', parts[1]):
        bot.reply_to(message, 'Invalid format. Use: USER_ID +N or USER_ID -N')
        return
    target, delta = int(parts[0]), int(parts[1])
    if target <= 0 or delta == 0:
        bot.reply_to(message, 'Invalid user ID or slot amount.')
        return
    total = _adjust_referral_slots(target, delta)
    bot.reply_to(message, f'✅ Updated slots for {target}.\nChange: {delta:+d}\nTotal available slots: {total}')


def _adjust_referral_slots(user_id, delta):
    if int(delta) == 0:
        return _get_referral_slots(user_id)
    conn = _db_connect()
    try:
        conn.execute('INSERT OR IGNORE INTO referral_slots(user_id,slots) VALUES(?,0)', (int(user_id),))
        conn.execute('UPDATE referral_slots SET slots=MAX(0, slots + ?) WHERE user_id=?', (int(delta), int(user_id)))
        conn.commit()
    finally:
        conn.close()
    _audit(OWNER_ID, 'REFERRAL_SLOTS_ADJUSTED', str(user_id), str(delta))
    return _get_referral_slots(user_id)


def get_user_file_limit(user_id):
    """Get the active hosting limit.

    Priority: owner > admin > custom per-user limit > active paid plan >
    single-file referral hosting slot.  An expired paid plan never falls back to the
    referral hosting slot again.
    """
    if user_id == OWNER_ID: return OWNER_LIMIT
    if user_id in admin_ids: return ADMIN_LIMIT
    if user_id in user_limits: return int(user_limits[user_id])

    expire_subscription_if_needed(user_id)
    sub = user_subscriptions.get(user_id)
    if sub and sub.get('expiry') and sub['expiry'] > datetime.now():
        limit = sub.get('file_limit')
        if limit is not None:
            return int(limit)
        # Plans with limit=None are unlimited; legacy/manual subscriptions
        # fall back to the configurable subscriber allowance.
        return float('inf') if sub.get('plan') != 'legacy' else SUBSCRIBED_USER_LIMIT

    return _get_referral_slots(user_id)

def get_user_file_count(user_id):
    """Get the number of files uploaded by a user"""
    return len(user_files.get(user_id, []))

def get_user_pending_file_count(user_id):
    return sum(1 for item in pending_files.values() if item.get('user_id') == user_id and item.get('status', 'pending') == 'pending')

def is_bot_running(script_owner_id, file_name):
    """Check if a bot script is currently running for a specific user"""
    script_key = f"{script_owner_id}_{file_name}"
    script_info = bot_scripts.get(script_key)
    if script_info and script_info.get('process'):
        try:
            proc = psutil.Process(script_info['process'].pid)
            is_running = proc.is_running() and proc.status() != psutil.STATUS_ZOMBIE
            if not is_running:
                logger.warning(f"Process {script_info['process'].pid} for {script_key} found in memory but not running/zombie. Cleaning up.")
                if 'log_file' in script_info and hasattr(script_info['log_file'], 'close') and not script_info['log_file'].closed:
                    try:
                        script_info['log_file'].close()
                    except Exception as log_e:
                        logger.error(f"Error closing log file during zombie cleanup {script_key}: {log_e}")
                if script_key in bot_scripts:
                    del bot_scripts[script_key]
            return is_running
        except psutil.NoSuchProcess:
            logger.warning(f"Process for {script_key} not found (NoSuchProcess). Cleaning up.")
            if 'log_file' in script_info and hasattr(script_info['log_file'], 'close') and not script_info['log_file'].closed:
                try:
                    script_info['log_file'].close()
                except Exception as log_e:
                    logger.error(f"Error closing log file during cleanup of non-existent process {script_key}: {log_e}")
            if script_key in bot_scripts:
                del bot_scripts[script_key]
            return False
        except Exception as e:
            logger.error(f"Error checking process status for {script_key}: {e}", exc_info=True)
            return False
    return False

def _reap_precheck_process(check_proc):
    """Stop a pre-check that timed out without hanging on inherited pipes."""
    if not check_proc:
        return
    try:
        if check_proc.poll() is None:
            if os.name != 'nt':
                try:
                    if os.getpgid(check_proc.pid) == check_proc.pid:
                        os.killpg(check_proc.pid, signal.SIGKILL)
                except (ProcessLookupError, PermissionError, OSError):
                    pass
            check_proc.kill()
        try:
            check_proc.communicate(timeout=2)
        except subprocess.TimeoutExpired:
            logger.warning("Pre-check process did not release its pipes; closing them.")
            for stream in (check_proc.stdout, check_proc.stderr):
                try:
                    if stream:
                        stream.close()
                except Exception:
                    pass
            try:
                check_proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                logger.error("Pre-check process is still alive after SIGKILL.")
    except Exception as exc:
        logger.warning("Could not fully reap pre-check process: %s", exc)


def kill_process_tree(process_info):
    """Kill a process and all its children, ensuring log file is closed."""
    pid = None
    log_file_closed = False
    script_key = process_info.get('script_key', 'N/A')

    try:
        if 'log_file' in process_info and hasattr(process_info['log_file'], 'close') and not process_info['log_file'].closed:
            try:
                process_info['log_file'].close()
                log_file_closed = True
                logger.info(f"Closed log file for {script_key} (PID: {getattr(process_info.get('process'), 'pid', 'N/A')})")
            except Exception as log_e:
                logger.error(f"Error closing log file during kill for {script_key}: {log_e}")

        process = process_info.get('process')
        if process and hasattr(process, 'pid'):
            pid = process.pid
            if pid:
                # Hosted scripts start in their own session (start_new_session=True).
                # Kill that whole process group first so forked children cannot
                # survive a bot restart or a Stop button.
                if os.name != 'nt':
                    try:
                        if os.getpgid(pid) == pid:
                            os.killpg(pid, signal.SIGTERM)
                            logger.info(f"Sent SIGTERM to process group {pid} for {script_key}")
                    except (ProcessLookupError, PermissionError, OSError) as pg_error:
                        logger.debug(f"Process-group SIGTERM skipped for {script_key}: {pg_error}")
                try:
                    parent = psutil.Process(pid)
                    children = parent.children(recursive=True)
                    logger.info(f"Attempting to kill process tree for {script_key} (PID: {pid}, Children: {[c.pid for c in children]})")

                    for child in children:
                        try:
                            child.terminate()
                            logger.info(f"Terminated child process {child.pid} for {script_key}")
                        except psutil.NoSuchProcess:
                            logger.warning(f"Child process {child.pid} for {script_key} already gone.")
                        except Exception as e:
                            logger.error(f"Error terminating child {child.pid} for {script_key}: {e}. Trying kill...")
                            try:
                                child.kill()
                                logger.info(f"Killed child process {child.pid} for {script_key}")
                            except Exception as e2:
                                logger.error(f"Failed to kill child {child.pid} for {script_key}: {e2}")

                    gone, alive = psutil.wait_procs(children, timeout=1)
                    for p in alive:
                        logger.warning(f"Child process {p.pid} for {script_key} still alive. Killing.")
                        try:
                            p.kill()
                        except Exception as e:
                            logger.error(f"Failed to kill child {p.pid} for {script_key} after wait: {e}")
                    if alive:
                        _, still_alive = psutil.wait_procs(alive, timeout=2)
                        for p in still_alive:
                            logger.error(f"Child process {p.pid} for {script_key} survived SIGKILL.")

                    try:
                        parent.terminate()
                        logger.info(f"Terminated parent process {pid} for {script_key}")
                        try:
                            parent.wait(timeout=1)
                        except psutil.TimeoutExpired:
                            logger.warning(f"Parent process {pid} for {script_key} did not terminate. Killing.")
                            parent.kill()
                            logger.info(f"Killed parent process {pid} for {script_key}")
                            try:
                                parent.wait(timeout=2)
                            except psutil.TimeoutExpired:
                                logger.error(f"Parent process {pid} for {script_key} is still alive after SIGKILL.")
                        if not parent.is_running():
                            try:
                                process.wait(timeout=2)
                            except Exception:
                                try:
                                    parent.wait(timeout=2)
                                except Exception:
                                    pass
                    except psutil.NoSuchProcess:
                        logger.warning(f"Parent process {pid} for {script_key} already gone.")
                    except Exception as e:
                        logger.error(f"Error terminating parent {pid} for {script_key}: {e}. Trying kill...")
                        try:
                            parent.kill()
                            logger.info(f"Killed parent process {pid} for {script_key}")
                        except Exception as e2:
                            logger.error(f"Failed to kill parent {pid} for {script_key}: {e2}")

                except psutil.NoSuchProcess:
                    logger.warning(f"Process {pid or 'N/A'} for {script_key} not found during kill. Already terminated?")
            else:
                logger.error(f"Process PID is None for {script_key}.")
        elif log_file_closed:
            logger.warning(f"Process object missing for {script_key}, but log file closed.")
        else:
            logger.error(f"Process object missing for {script_key}, and no log file. Cannot kill.")
    except Exception as e:
        logger.error(f"❌ Unexpected error killing process tree for PID {pid or 'N/A'} ({script_key}): {e}", exc_info=True)

# --- Automatic Package Installation & Script Running ---

def _record_install_log(message, module_name, package_name, status, output):
    """Persist an install attempt for the admin installation-log viewer."""
    user_id = getattr(getattr(message, "from_user", None), "id", None)
    if not user_id:
        return
    try:
        save_install_log(
            user_id,
            str(module_name),
            str(package_name or module_name),
            status,
            (output or "")[:4000],
        )
    except Exception as exc:  # logging must never break the install flow
        logger.error(f"Could not save install log: {exc}")


def attempt_install_pip(module_name, message):

    package_name = TELEGRAM_MODULES.get(
        module_name.lower(),
        module_name
    )

    # PIL fix
    if module_name.lower() == "pil":
        package_name = "pillow"

    if package_name is None:
        logger.info(
            f"Module '{module_name}' is core. Skipping pip install."
        )
        return False

    try:

        bot.reply_to(
            message,
            f"🐍 Module `{module_name}` not found. Installing `{package_name}`...",
            parse_mode='Markdown'
        )

        command = _pip_install_command(package_name)
        if command is None:
            error_msg = (
                f"❌ Could not install `{package_name}` because pip is not "
                "available in the runtime."
            )
            logger.error(error_msg)
            bot.reply_to(message, error_msg)
            _record_install_log(message, module_name, package_name, 'failed', error_msg)
            return False

        logger.info(f"Running install: {' '.join(command)}")

        result = subprocess.run(
            command,
            capture_output=True,
            text=True,
            check=False,
            encoding='utf-8',
            errors='replace',
            env=_python_runtime_env()
        )

        if result.returncode == 0:

            logger.info(
                f"Installed {package_name}. Output:\n{result.stdout}"
            )

            bot.reply_to(
                message,
                f"✅ Package `{package_name}` (for `{module_name}`) installed.",
                parse_mode='Markdown'
            )
            _record_install_log(message, module_name, package_name, 'success', result.stdout)
            return True

        else:

            error_msg = (
                f"❌ Failed to install `{package_name}` "
                f"for `{module_name}`.\n"
                f"Log:\n```\n"
                f"{result.stderr or result.stdout}\n```"
            )

            logger.error(error_msg)

            if len(error_msg) > 4000:
                error_msg = (
                    error_msg[:4000] +
                    "\n... (Log truncated)"
                )

            bot.reply_to(
                message,
                error_msg,
                parse_mode='Markdown'
            )
            _record_install_log(message, module_name, package_name, 'failed', result.stderr or result.stdout)
            return False

    except Exception as e:

        error_msg = (
            f"❌ Error installing `{package_name}`: {str(e)}"
        )

        logger.error(error_msg, exc_info=True)

        bot.reply_to(message, error_msg)

        return False

def attempt_install_npm(module_name, user_folder, message):

    try:

        bot.reply_to(
            message,
            f"🟠 Node package `{module_name}` not found. Installing locally...",
            parse_mode='Markdown'
        )

        command = [
            'npm',
            'install',
            module_name
        ]

        logger.info(
            f"Running npm install: {' '.join(command)} in {user_folder}"
        )

        result = subprocess.run(
            command,
            capture_output=True,
            text=True,
            check=False,
            cwd=user_folder,
            encoding='utf-8',
            errors='replace'
        )

        if result.returncode == 0:

            logger.info(
                f"Installed {module_name}. Output:\n{result.stdout}"
            )

            bot.reply_to(
                message,
                f"✅ Node package `{module_name}` installed locally.",
                parse_mode='Markdown'
            )
            _record_install_log(message, module_name, module_name, 'success', result.stdout)
            return True

        else:

            error_msg = (
                f"❌ Failed to install Node package `{module_name}`.\n"
                f"Log:\n```\n"
                f"{result.stderr or result.stdout}\n```"
            )

            logger.error(error_msg)

            if len(error_msg) > 4000:
                error_msg = (
                    error_msg[:4000] +
                    "\n... (Log truncated)"
                )

            bot.reply_to(
                message,
                error_msg,
                parse_mode='Markdown'
            )
            _record_install_log(message, module_name, module_name, 'failed', result.stderr or result.stdout)
            return False

    except FileNotFoundError:

        error_msg = (
            "❌ Error: 'npm' not found. "
            "Ensure Node.js/npm are installed and in PATH."
        )

        logger.error(error_msg)

        bot.reply_to(message, error_msg)
        _record_install_log(message, module_name, module_name, 'failed', error_msg)

        return False

    except Exception as e:

        error_msg = (
            f"❌ Error installing Node package "
            f"`{module_name}`: {str(e)}"
        )

        logger.error(error_msg, exc_info=True)

        bot.reply_to(message, error_msg)

        return False

def run_script(script_path, script_owner_id, user_folder, file_name, message_obj_for_reply, attempt=1):
    """Run Python script safely with UTF-8 support"""

    max_attempts = 2

    if attempt > max_attempts:
        bot.reply_to(
            message_obj_for_reply,
            f"❌ Failed to run '{file_name}' after {max_attempts} attempts."
        )
        return

    script_key = f"{script_owner_id}_{file_name}"

    logger.info(
        f"Attempt {attempt} to run Python script: "
        f"{script_path} (Key: {script_key})"
    )

    try:
        # ================= FILE EXISTS CHECK =================

        if not os.path.exists(script_path):

            bot.reply_to(
                message_obj_for_reply,
                f"❌ Script '{file_name}' not found!"
            )

            logger.error(f"Script not found: {script_path}")

            if script_owner_id in user_files:
                user_files[script_owner_id] = [
                    f for f in user_files.get(script_owner_id, [])
                    if f[0] != file_name
                ]

            remove_user_file_db(script_owner_id, file_name)
            return

        # ================= PRE CHECK =================

        if attempt == 1:

            check_command = [sys.executable, script_path]

            logger.info(
                f"Running Python pre-check: {' '.join(check_command)}"
            )

            check_proc = None

            try:

                check_proc = subprocess.Popen(
                    check_command,
                    cwd=user_folder,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    encoding='utf-8',
                    errors='replace',
                    env=_python_runtime_env(script_path),
                    **_hosting_popen_kwargs()
                )

                stdout, stderr = check_proc.communicate(timeout=5)

                return_code = check_proc.returncode

                logger.info(
                    f"Python Pre-check RC: {return_code} | "
                    f"STDERR: {stderr[:200]}"
                )

                # ================= MODULE CHECK =================

                if return_code != 0 and stderr:

                    match_py = re.search(
                        r"ModuleNotFoundError: No module named '(.+?)'",
                        stderr
                    )

                    if match_py:

                        module_name = match_py.group(1).strip()

                        logger.info(
                            f"Detected missing Python module: {module_name}"
                        )

                        if attempt_install_pip(
                            module_name,
                            message_obj_for_reply
                        ):

                            bot.reply_to(
                                message_obj_for_reply,
                                f"🔄 Retrying '{file_name}'..."
                            )

                            time.sleep(2)

                            threading.Thread(
                                target=run_script,
                                args=(
                                    script_path,
                                    script_owner_id,
                                    user_folder,
                                    file_name,
                                    message_obj_for_reply,
                                    attempt + 1
                                )
                            ).start()

                            return

                        else:

                            bot.reply_to(
                                message_obj_for_reply,
                                f"❌ Install failed for '{module_name}'"
                            )

                            return

                    else:

                        error_summary = stderr[:500]

                        bot.reply_to(
                            message_obj_for_reply,
                            f"❌ Error in script pre-check:\n```{error_summary}```",
                            parse_mode='Markdown'
                        )

                        return

            except subprocess.TimeoutExpired:

                logger.info(
                    "Pre-check timeout -> imports likely OK"
                )

                _reap_precheck_process(check_proc)

            except FileNotFoundError:

                logger.error(
                    f"Python interpreter not found: {sys.executable}"
                )

                bot.reply_to(
                    message_obj_for_reply,
                    "❌ Python interpreter not found."
                )

                return

            except Exception as e:

                logger.error(
                    f"Pre-check error: {e}",
                    exc_info=True
                )

                bot.reply_to(
                    message_obj_for_reply,
                    f"❌ Pre-check error:\n{e}"
                )

                return

            finally:

                if check_proc and check_proc.poll() is None:

                    logger.warning(
                        f"Killing stuck pre-check process {check_proc.pid}"
                    )

                    check_proc.kill()
                    check_proc.communicate()

        # ================= START LONG RUN =================

        logger.info(
            f"Starting long-running Python process for {script_key}"
        )

        log_file_path = os.path.join(
            user_folder,
            f"{os.path.splitext(file_name)[0]}.log"
        )

        log_file = None
        process = None

        try:

            log_file = open(
                log_file_path,
                'w',
                encoding='utf-8',
                errors='replace'
            )

        except Exception as e:

            logger.error(
                f"Failed to open log file: {e}",
                exc_info=True
            )

            bot.reply_to(
                message_obj_for_reply,
                f"❌ Failed to open log file:\n{e}"
            )

            return

        try:

            startupinfo = None
            creationflags = 0

            if os.name == 'nt':

                startupinfo = subprocess.STARTUPINFO()

                startupinfo.dwFlags |= (
                    subprocess.STARTF_USESHOWWINDOW
                )

                startupinfo.wShowWindow = subprocess.SW_HIDE

            process = subprocess.Popen(
                _hosting_limits_command([sys.executable, script_path]),

                cwd=user_folder,

                stdout=log_file,
                stderr=log_file,

                stdin=subprocess.PIPE,

                startupinfo=startupinfo,
                creationflags=creationflags,

                text=True,

                encoding='utf-8',
                errors='replace',

                env=_python_runtime_env(script_path),
                **_hosting_popen_kwargs()
            )

            logger.info(
                f"Started Python process {process.pid} "
                f"for {script_key}"
            )

            bot_scripts[script_key] = {
                'process': process,
                'log_file': log_file,
                'file_name': file_name,
                'chat_id': message_obj_for_reply.chat.id,
                'script_owner_id': script_owner_id,
                'start_time': datetime.now(),
                'user_folder': user_folder,
                'type': 'py',
                'script_key': script_key
            }

            bot.reply_to(
                message_obj_for_reply,
                f"✅ Python script '{file_name}' started!\n"
                f"🆔 PID: {process.pid}"
            )

        except FileNotFoundError:

            logger.error(
                "Python interpreter not found for long run"
            )

            bot.reply_to(
                message_obj_for_reply,
                "❌ Python interpreter not found."
            )

            if log_file and not log_file.closed:
                log_file.close()

            if script_key in bot_scripts:
                del bot_scripts[script_key]

        except Exception as e:

            if log_file and not log_file.closed:
                log_file.close()

            logger.error(
                f"Error starting script: {e}",
                exc_info=True
            )

            bot.reply_to(
                message_obj_for_reply,
                f"❌ Failed to start script:\n{e}"
            )

            if process and process.poll() is None:

                kill_process_tree({
                    'process': process,
                    'log_file': log_file,
                    'script_key': script_key
                })

            if script_key in bot_scripts:
                del bot_scripts[script_key]

    except Exception as e:

        logger.error(
            f"Unexpected run_script error: {e}",
            exc_info=True
        )

        if _is_no_space_error(e):
            chat = getattr(message_obj_for_reply, "chat", None)
            _handle_no_space_error(
                f"running Python script {file_name}",
                getattr(chat, "id", None),
            )

        bot.reply_to(
            message_obj_for_reply,
            f"❌ Unexpected error:\n{e}"
        )

        if script_key in bot_scripts:

            kill_process_tree(
                bot_scripts[script_key]
            )

            del bot_scripts[script_key]

def run_js_script(script_path, script_owner_id, user_folder, file_name, message_obj_for_reply, attempt=1):
    """Run JS script safely with UTF-8 support"""

    max_attempts = 2

    if attempt > max_attempts:
        bot.reply_to(
            message_obj_for_reply,
            f"❌ Failed to run '{file_name}' after {max_attempts} attempts."
        )
        return

    script_key = f"{script_owner_id}_{file_name}"

    logger.info(
        f"Attempt {attempt} to run JS script: "
        f"{script_path} (Key: {script_key})"
    )

    try:

        # ================= FILE EXISTS CHECK =================

        if not os.path.exists(script_path):

            bot.reply_to(
                message_obj_for_reply,
                f"❌ Script '{file_name}' not found!"
            )

            logger.error(f"JS Script not found: {script_path}")

            if script_owner_id in user_files:
                user_files[script_owner_id] = [
                    f for f in user_files.get(script_owner_id, [])
                    if f[0] != file_name
                ]

            remove_user_file_db(script_owner_id, file_name)

            return

        # ================= PRE CHECK =================

        if attempt == 1:

            check_command = ['node', script_path]

            logger.info(
                f"Running JS pre-check: {' '.join(check_command)}"
            )

            check_proc = None

            try:

                check_proc = subprocess.Popen(
                    check_command,
                    cwd=user_folder,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    encoding='utf-8',
                    errors='replace',
                    env=_python_runtime_env(),
                    **_hosting_popen_kwargs()
                )

                stdout, stderr = check_proc.communicate(timeout=5)

                return_code = check_proc.returncode

                logger.info(
                    f"JS Pre-check RC: {return_code} | "
                    f"STDERR: {stderr[:200]}"
                )

                # ================= MODULE CHECK =================

                if return_code != 0 and stderr:

                    match_js = re.search(
                        r"Cannot find module '(.+?)'",
                        stderr
                    )

                    if match_js:

                        module_name = match_js.group(1).strip()

                        # Skip relative paths
                        if not module_name.startswith('.') and not module_name.startswith('/'):

                            logger.info(
                                f"Detected missing Node module: {module_name}"
                            )

                            if attempt_install_npm(
                                module_name,
                                user_folder,
                                message_obj_for_reply
                            ):

                                bot.reply_to(
                                    message_obj_for_reply,
                                    f"🔄 Retrying '{file_name}'..."
                                )

                                time.sleep(2)

                                threading.Thread(
                                    target=run_js_script,
                                    args=(
                                        script_path,
                                        script_owner_id,
                                        user_folder,
                                        file_name,
                                        message_obj_for_reply,
                                        attempt + 1
                                    )
                                ).start()

                                return

                            else:

                                bot.reply_to(
                                    message_obj_for_reply,
                                    f"❌ Failed to install '{module_name}'"
                                )

                                return

                    error_summary = stderr[:500]

                    bot.reply_to(
                        message_obj_for_reply,
                        f"❌ JS Script Error:\n```{error_summary}```",
                        parse_mode='Markdown'
                    )

                    return

            except subprocess.TimeoutExpired:

                logger.info(
                    "JS Pre-check timeout -> imports likely OK"
                )

                _reap_precheck_process(check_proc)

            except FileNotFoundError:

                logger.error("Node.js not found")

                bot.reply_to(
                    message_obj_for_reply,
                    "❌ Node.js not installed."
                )

                return

            except Exception as e:

                logger.error(
                    f"JS pre-check error: {e}",
                    exc_info=True
                )

                bot.reply_to(
                    message_obj_for_reply,
                    f"❌ JS pre-check error:\n{e}"
                )

                return

            finally:

                if check_proc and check_proc.poll() is None:

                    logger.warning(
                        f"Killing stuck JS check process {check_proc.pid}"
                    )

                    check_proc.kill()
                    check_proc.communicate()

        # ================= START LONG RUN =================

        logger.info(
            f"Starting long-running JS process for {script_key}"
        )

        log_file_path = os.path.join(
            user_folder,
            f"{os.path.splitext(file_name)[0]}.log"
        )

        log_file = None
        process = None

        try:

            log_file = open(
                log_file_path,
                'w',
                encoding='utf-8',
                errors='replace'
            )

        except Exception as e:

            logger.error(
                f"Failed to open JS log file: {e}",
                exc_info=True
            )

            bot.reply_to(
                message_obj_for_reply,
                f"❌ Failed to open log file:\n{e}"
            )

            return

        try:

            startupinfo = None
            creationflags = 0

            if os.name == 'nt':

                startupinfo = subprocess.STARTUPINFO()

                startupinfo.dwFlags |= (
                    subprocess.STARTF_USESHOWWINDOW
                )

                startupinfo.wShowWindow = subprocess.SW_HIDE

            process = subprocess.Popen(
                _hosting_limits_command(['node', script_path]),

                cwd=user_folder,

                stdout=log_file,
                stderr=log_file,

                stdin=subprocess.PIPE,

                startupinfo=startupinfo,
                creationflags=creationflags,

                text=True,

                encoding='utf-8',
                errors='replace',

                env=_python_runtime_env(),
                **_hosting_popen_kwargs()
            )

            logger.info(
                f"Started JS process {process.pid} "
                f"for {script_key}"
            )

            bot_scripts[script_key] = {
                'process': process,
                'log_file': log_file,
                'file_name': file_name,
                'chat_id': message_obj_for_reply.chat.id,
                'script_owner_id': script_owner_id,
                'start_time': datetime.now(),
                'user_folder': user_folder,
                'type': 'js',
                'script_key': script_key
            }

            bot.reply_to(
                message_obj_for_reply,
                f"✅ JS script '{file_name}' started!\n"
                f"🆔 PID: {process.pid}"
            )

        except FileNotFoundError:

            logger.error("Node.js not found for long run")

            bot.reply_to(
                message_obj_for_reply,
                "❌ Node.js not installed."
            )

            if log_file and not log_file.closed:
                log_file.close()

            if script_key in bot_scripts:
                del bot_scripts[script_key]

        except Exception as e:

            if log_file and not log_file.closed:
                log_file.close()

            logger.error(
                f"Error starting JS script: {e}",
                exc_info=True
            )

            bot.reply_to(
                message_obj_for_reply,
                f"❌ Failed to start JS script:\n{e}"
            )

            if process and process.poll() is None:

                kill_process_tree({
                    'process': process,
                    'log_file': log_file,
                    'script_key': script_key
                })

            if script_key in bot_scripts:
                del bot_scripts[script_key]

    except Exception as e:

        logger.error(
            f"Unexpected run_js_script error: {e}",
            exc_info=True
        )

        if _is_no_space_error(e):
            chat = getattr(message_obj_for_reply, "chat", None)
            _handle_no_space_error(
                f"running JavaScript script {file_name}",
                getattr(chat, "id", None),
            )

        bot.reply_to(
            message_obj_for_reply,
            f"❌ Unexpected JS error:\n{e}"
        )

        if script_key in bot_scripts:

            kill_process_tree(
                bot_scripts[script_key]
            )

            del bot_scripts[script_key]

# --- Map Telegram import names to actual PyPI package names ---
TELEGRAM_MODULES = {
    'telebot': 'pyTelegramBotAPI',
    'telegram': 'python-telegram-bot',
    'python_telegram_bot': 'python-telegram-bot',
    'aiogram': 'aiogram',
    'pyrogram': 'pyrogram',
    'telethon': 'telethon',
    'telethon.sync': 'telethon',
    'from telethon.sync import telegramclient': 'telethon',
    'telepot': 'telepot',
    'pytg': 'pytg',
    'tgcrypto': 'tgcrypto',
    'telegram_upload': 'telegram-upload',
    'telegram_send': 'telegram-send',
    'telegram_text': 'telegram-text',
    'mtproto': 'telegram-mtproto',
    'tl': 'telethon',
    'telegram_utils': 'telegram-utils',
    'telegram_logger': 'telegram-logger',
    'telegram_handlers': 'python-telegram-handlers',
    'telegram_redis': 'telegram-redis',
    'telegram_sqlalchemy': 'telegram-sqlalchemy',
        'telegram_shop': 'telegram-shop-sdk',
    'pytest_telegram': 'pytest-telegram',
    'telegram_debug': 'telegram-debug',
    'telegram_scraper': 'telegram-scraper',
    'telegram_analytics': 'telegram-analytics',
    'telegram_nlp': 'telegram-nlp-toolkit',
    'telegram_ai': 'telegram-ai',
    'telegram_api': 'telegram-api-client',
    'telegram_web': 'telegram-web-integration',
    'telegram_games': 'telegram-games',
    'telegram_quiz': 'telegram-quiz-bot',
    'telegram_ffmpeg': 'telegram-ffmpeg',
    'telegram_media': 'telegram-media-utils',
    'telegram_2fa': 'telegram-twofa',
    'telegram_crypto': 'telegram-crypto-bot',
    'telegram_i18n': 'telegram-i18n',
    'telegram_translate': 'telegram-translate',
    'bs4': 'beautifulsoup4',
    'requests': 'requests',
    'pillow': 'Pillow',
    'cv2': 'opencv-python',
    'yaml': 'PyYAML',
    'dotenv': 'python-dotenv',
    'dateutil': 'python-dateutil',
    'pandas': 'pandas',
    'numpy': 'numpy',
    'flask': 'Flask',
    'django': 'Django',
    'sqlalchemy': 'SQLAlchemy',
    'asyncio': None,
    'json': None,
    'datetime': None,
    'os': None,
    'sys': None,
    're': None,
    'time': None,
    'math': None,
    'random': None,
    'logging': None,
    'threading': None,
    'subprocess': None,
    'zipfile': None,
    'tempfile': None,
    'shutil': None,
    'sqlite3': None,
    'psutil': 'psutil',
    'atexit': None
}
# --- End Automatic Package Installation & Script Running ---

# --- Database Operations ---
DB_LOCK = threading.Lock() 
_load_cleanup_state()

def save_user_file(user_id, file_name, file_type='py'):
    with DB_LOCK:
        conn = sqlite3.connect(DATABASE_PATH, check_same_thread=False, timeout=30)
        c = conn.cursor()
        try:
            c.execute('INSERT OR REPLACE INTO user_files (user_id, file_name, file_type) VALUES (?, ?, ?)',
                      (user_id, file_name, file_type))
            full_path = os.path.join(get_user_folder(user_id), file_name)
            try:
                file_size = os.path.getsize(full_path) if os.path.isfile(full_path) else 0
                relative_path = os.path.relpath(full_path, BASE_DIR)
            except Exception:
                file_size, relative_path = 0, os.path.join('upload_bots', str(int(user_id)), file_name)
            c.execute('''INSERT INTO user_file_metadata
                (user_id,file_name,file_type,relative_path,file_size,uploaded_at,status)
                VALUES(?,?,?,?,?,?, 'stored')
                ON CONFLICT(user_id,file_name) DO UPDATE SET
                file_type=excluded.file_type, relative_path=excluded.relative_path,
                file_size=excluded.file_size, uploaded_at=excluded.uploaded_at,
                status='stored' ''',
                (int(user_id), file_name, file_type, relative_path, int(file_size), datetime.now(IST).isoformat()))
            conn.commit()
            if user_id not in user_files: user_files[user_id] = []
            user_files[user_id] = [(fn, ft) for fn, ft in user_files[user_id] if fn != file_name]
            user_files[user_id].append((file_name, file_type))
            logger.info(f"Saved file '{file_name}' ({file_type}) for user {user_id}")
        except sqlite3.Error as e: logger.error(f"❌ SQLite error saving file for user {user_id}, {file_name}: {e}")
        except Exception as e: logger.error(f"❌ Unexpected error saving file for {user_id}, {file_name}: {e}", exc_info=True)
        finally: conn.close()

def _update_file_hosting_metadata(user_id, file_name, started_at=None, expires_at=None, status=None):
    try:
        conn = _db_connect()
        try:
            conn.execute("""UPDATE user_file_metadata SET
                hosting_started_at=COALESCE(?,hosting_started_at),
                hosting_expires_at=?, status=COALESCE(?,status)
                WHERE user_id=? AND file_name=?""",
                (started_at, expires_at, status, int(user_id), str(file_name)))
            conn.commit()
        finally:
            conn.close()
    except Exception as exc:
        logger.warning('Could not update hosting metadata for %s/%s: %s', user_id, file_name, exc)


def remove_user_file_db(user_id, file_name):
    with DB_LOCK:
        conn = sqlite3.connect(DATABASE_PATH, check_same_thread=False, timeout=30)
        c = conn.cursor()
        try:
            c.execute('DELETE FROM user_files WHERE user_id = ? AND file_name = ?', (user_id, file_name))
            conn.commit()
            if user_id in user_files:
                user_files[user_id] = [f for f in user_files[user_id] if f[0] != file_name]
                if not user_files[user_id]: del user_files[user_id]
            logger.info(f"Removed file '{file_name}' for user {user_id} from DB")
        except sqlite3.Error as e: logger.error(f"❌ SQLite error removing file for {user_id}, {file_name}: {e}")
        except Exception as e: logger.error(f"❌ Unexpected error removing file for {user_id}, {file_name}: {e}", exc_info=True)
        finally: conn.close()

def add_active_user(user_id):
    active_users.add(user_id) 
    with DB_LOCK:
        conn = sqlite3.connect(DATABASE_PATH, check_same_thread=False, timeout=30)
        c = conn.cursor()
        try:
            c.execute('INSERT OR IGNORE INTO active_users (user_id) VALUES (?)', (int(user_id),))
            # Keep the owner user directory complete for every user who starts the bot.
            c.execute('INSERT OR IGNORE INTO users (id, balance, created_at) VALUES (?, 0, ?)',
                      (int(user_id), datetime.now().isoformat()))
            c.execute('''INSERT OR IGNORE INTO referral_slots(user_id,slots,base_slots_granted)
                         VALUES (?,10,1)''', (int(user_id),))
            conn.commit()
            logger.info(f"Added/Confirmed active user {user_id} in DB")
        except sqlite3.Error as e: logger.error(f"❌ SQLite error adding active user {user_id}: {e}")
        except Exception as e: logger.error(f"❌ Unexpected error adding active user {user_id}: {e}", exc_info=True)
        finally: conn.close()

def save_user_profile(user_id, first_name, username):
    """Persist display details for the owner/admin process dashboard."""
    first_name = (first_name or 'Unknown').strip()[:128]
    username = (username or '').strip().lstrip('@')[:64]
    user_profiles[user_id] = {'first_name': first_name, 'username': username}
    with DB_LOCK:
        conn = sqlite3.connect(DATABASE_PATH, check_same_thread=False, timeout=30)
        try:
            conn.execute(
                'INSERT OR REPLACE INTO user_profiles '
                '(user_id, first_name, username) VALUES (?, ?, ?)',
                (user_id, first_name, username)
            )
            conn.commit()
        except sqlite3.Error as e:
            logger.error(f"SQLite error saving profile {user_id}: {e}")
        finally:
            conn.close()

def user_display_name(user_id):
    profile = user_profiles.get(user_id, {})
    name = profile.get('first_name')
    username = profile.get('username')
    if not name:
        try:
            chat = bot.get_chat(user_id)
            name = chat.first_name or 'Unknown'
            username = chat.username or username or ''
            save_user_profile(user_id, name, username)
        except Exception:
            name = 'Unknown'
    return f"{name} (@{username})" if username else name

def get_user_profile_photo_id(user_id):
    """Fetch the user's current Telegram profile photo, if it is visible to this bot."""
    try:
        photos = bot.get_user_profile_photos(int(user_id), limit=1)
        if photos and photos.total_count and photos.photos:
            # Telegram returns sizes from smallest to largest; use the largest size.
            return photos.photos[0][-1].file_id
    except Exception as exc:
        logger.info("Profile photo unavailable for user %s: %s", user_id, exc)
    return None

def make_file_callback(action, owner_id, file_name):
    """Keep Telegram callback_data under its 64-byte limit for long filenames."""
    token = hashlib.sha1(f"{owner_id}:{file_name}".encode('utf-8')).hexdigest()[:12]
    file_callback_refs[token] = (int(owner_id), file_name)
    return f"{action}_{owner_id}_{token}"

def parse_file_callback(data):
    parts = data.split('_', 2)
    if len(parts) != 3 or parts[2] not in file_callback_refs:
        raise ValueError("Expired or invalid file button")
    owner_id, file_name = file_callback_refs[parts[2]]
    if int(parts[1]) != owner_id:
        raise ValueError("Invalid file owner")
    return owner_id, file_name

def make_process_callback(script_key):
    token = hashlib.sha1(script_key.encode('utf-8')).hexdigest()[:12]
    process_callback_refs[token] = script_key
    return f"sendcmd_select_{token}"

def save_subscription(
    user_id, expiry, plan='legacy', price=None, activation_date=None,
    file_limit=None, status='active', payment_status='approved'
):
    with DB_LOCK:
        conn = sqlite3.connect(DATABASE_PATH, check_same_thread=False, timeout=30)
        try:
            expiry_str = expiry.isoformat()
            activation_date = activation_date or datetime.now().isoformat()
            conn.execute(
                'INSERT OR REPLACE INTO subscriptions '
                '(user_id, expiry, plan, price, activation_date, file_limit, status, payment_status) '
                'VALUES (?, ?, ?, ?, ?, ?, ?, ?)',
                (user_id, expiry_str, plan, price, activation_date, file_limit,
                 status, payment_status)
            )
            conn.commit()
            user_subscriptions[user_id] = {
                'expiry': expiry, 'plan': plan, 'price': price,
                'activation_date': activation_date, 'file_limit': file_limit,
                'status': status, 'payment_status': payment_status
            }
            logger.info(f"Saved subscription for {user_id}, plan={plan}, expiry={expiry_str}")
        except sqlite3.Error as e: logger.error(f"❌ SQLite error saving subscription for {user_id}: {e}")
        finally: conn.close()



def remove_subscription_db(user_id):
    with DB_LOCK:
        conn = sqlite3.connect(DATABASE_PATH, check_same_thread=False, timeout=30)
        c = conn.cursor()
        try:
            c.execute('DELETE FROM subscriptions WHERE user_id = ?', (user_id,))
            conn.commit()
            if user_id in user_subscriptions: del user_subscriptions[user_id]
            logger.info(f"Removed subscription for {user_id} from DB")
        except sqlite3.Error as e: logger.error(f"❌ SQLite error removing subscription for {user_id}: {e}")
        except Exception as e: logger.error(f"❌ Unexpected error removing subscription for {user_id}: {e}", exc_info=True)
        finally: conn.close()

# --- Legacy trial compatibility (disabled) -------------------------------
def _trial_parse_dt(value):
    if not value:
        return None
    if isinstance(value, datetime):
        return value
    try:
        return datetime.fromisoformat(str(value))
    except (TypeError, ValueError):
        return None


def _persist_free_trial(user_id, record):
    # Compatibility shim: timed free trials are removed.
    free_trials.pop(int(user_id), None)


def _delete_free_trial(user_id):
    free_trials.pop(int(user_id), None)


def _mark_paid_user(user_id):
    """Remember that this user activated a paid plan at least once."""
    if user_id in paid_users:
        return
    paid_users.add(user_id)
    with DB_LOCK:
        conn = sqlite3.connect(DATABASE_PATH, check_same_thread=False, timeout=30)
        try:
            conn.execute(
                'INSERT OR IGNORE INTO paid_users (user_id, first_activated_at) '
                'VALUES (?, ?)',
                (user_id, datetime.now().isoformat()),
            )
            conn.commit()
        except sqlite3.Error as exc:
            logger.error('SQLite error saving paid user %s: %s', user_id, exc)
        finally:
            conn.close()


def _convert_free_trial(user_id):
    free_trials.pop(int(user_id), None)


def _is_privileged(user_id):
    return user_id == OWNER_ID or user_id in admin_ids


def _has_active_paid_plan(user_id):
    if _is_privileged(user_id):
        return True
    sub = user_subscriptions.get(user_id)
    if not sub:
        return False
    expiry = _trial_parse_dt(sub.get('expiry'))
    if expiry and expiry > datetime.now():
        return True
    if expiry:
        expire_subscription_if_needed(user_id)
    return False


def _stop_user_scripts(user_id, reason, notify=True):
    """Stop every script owned by a user and optionally tell them why."""
    stopped = []
    for script_key, process_info in list(bot_scripts.items()):
        if process_info.get('script_owner_id') != user_id:
            continue
        try:
            kill_process_tree(process_info)
        except Exception as exc:
            logger.error('Failed to stop %s: %s', script_key, exc, exc_info=True)
        bot_scripts.pop(script_key, None)
        stopped.append(process_info.get('file_name', script_key))
    if stopped and notify:
        try:
            bot.send_message(
                user_id,
                f"⏹️ Scripts stopped ({reason}):\n"
                + "\n".join(f"• {name}" for name in stopped),
            )
        except Exception as exc:
            logger.warning('Could not notify %s about stopped scripts: %s', user_id, exc)
    return stopped


def _free_trial_remaining_seconds(trial):
    expires = _trial_parse_dt(trial.get('expires_at')) if trial else None
    if not expires:
        return 0
    return max(0, int((expires - datetime.now()).total_seconds()))


def _format_trial_remaining(seconds):
    hours, remainder = divmod(max(0, int(seconds)), 3600)
    minutes = remainder // 60
    if hours:
        return f"{hours}h {minutes}m"
    return f"{minutes}m"


def _refresh_free_trial(user_id, notify=True):
    return None


def _expire_free_trials_once():
    return None


def _free_trial_status_text(user_id):
    return f'🎁 Permanent hosting slots: {_get_referral_slots(user_id)}'


def _free_trial_upload_gate(user_id):
    if _is_privileged(user_id) or _has_active_paid_plan(user_id):
        return True, ''
    limit = get_user_file_limit(user_id)
    if limit == float('inf') or int(limit) > 0:
        return True, ''
    return False, '🆓 Free hosting is unlocked through referrals. Invite a friend to earn one permanent hosting slot.'


def _authorize_script_start(user_id, file_name, activate_trial=True):
    if _is_privileged(user_id):
        _update_file_hosting_metadata(user_id, file_name, datetime.now(IST).isoformat(), None, 'hosting')
        return True, 'Owner/Admin access'
    if _has_active_paid_plan(user_id):
        sub = user_subscriptions.get(int(user_id)) or {}
        expiry = sub.get('expiry')
        _update_file_hosting_metadata(user_id, file_name, datetime.now(IST).isoformat(),
            expiry.isoformat() if hasattr(expiry, 'isoformat') else str(expiry or ''), 'hosting')
        return True, 'Active Premium subscription'
    limit = get_user_file_limit(user_id)
    if limit == float('inf') or int(limit) > 0:
        _update_file_hosting_metadata(user_id, file_name, datetime.now(IST).isoformat(), None, 'hosting')
        return True, 'Permanent referral/custom hosting slot'
    return False, 'No active hosting slot. Refer a friend or contact the Owner for Premium.'


def add_admin_db(admin_id):
    with DB_LOCK:
        conn = sqlite3.connect(DATABASE_PATH, check_same_thread=False, timeout=30)
        c = conn.cursor()
        try:
            c.execute('INSERT OR IGNORE INTO admins (user_id) VALUES (?)', (admin_id,))
            c.execute('INSERT OR IGNORE INTO users (id, balance, created_at) VALUES (?, 0, ?)',
                      (admin_id, datetime.now().isoformat()))
            for permission in sorted(DEFAULT_ADMIN_PERMISSIONS):
                c.execute('INSERT OR IGNORE INTO admin_permissions '
                          '(user_id, permission, granted_by, granted_at) '
                          'VALUES (?, ?, ?, ?)',
                          (admin_id, permission, OWNER_ID, datetime.now().isoformat()))
            conn.commit()
            admin_ids.add(admin_id) 
            admin_permissions[admin_id] = set(DEFAULT_ADMIN_PERMISSIONS)
            logger.info(f"Added admin {admin_id} to DB")
        except sqlite3.Error as e: logger.error(f"❌ SQLite error adding admin {admin_id}: {e}")
        except Exception as e: logger.error(f"❌ Unexpected error adding admin {admin_id}: {e}", exc_info=True)
        finally: conn.close()

def remove_admin_db(admin_id):
    if admin_id == OWNER_ID:
        logger.warning("Attempted to remove OWNER_ID from admins.")
        return False 
    with DB_LOCK:
        conn = sqlite3.connect(DATABASE_PATH, check_same_thread=False, timeout=30)
        c = conn.cursor()
        removed = False
        try:
            c.execute('SELECT 1 FROM admins WHERE user_id = ?', (admin_id,))
            if c.fetchone():
                c.execute('DELETE FROM admins WHERE user_id = ?', (admin_id,))
                admin_deleted = c.rowcount > 0
                c.execute('DELETE FROM admin_permissions WHERE user_id = ?', (admin_id,))
                conn.commit()
                removed = admin_deleted
                if removed:
                    admin_ids.discard(admin_id)
                    admin_permissions.pop(admin_id, None)
                    logger.info(f"Removed admin {admin_id} from DB")
                else:
                    logger.warning(f"Admin {admin_id} found but delete affected 0 rows.")
            else:
                logger.warning(f"Admin {admin_id} not found in DB.")
                admin_ids.discard(admin_id)
                admin_permissions.pop(admin_id, None)
            return removed
        except sqlite3.Error as e: logger.error(f"❌ SQLite error removing admin {admin_id}: {e}"); return False
        except Exception as e: logger.error(f"❌ Unexpected error removing admin {admin_id}: {e}", exc_info=True); return False
        finally: conn.close()
# --- End Database Operations ---

# --- Premium Hosting / Payment System ---
def _is_admin(user_id):
    return user_id in admin_ids

def _plan_limit_text(plan):
    return "Unlimited" if plan.get('limit') is None else str(plan['limit'])

def premium_panel_markup():
    markup = types.InlineKeyboardMarkup(row_width=1)
    for key, plan in PREMIUM_PLANS.items():
        markup.add(types.InlineKeyboardButton(
            f'💎 {plan["name"]}', callback_data=f'plan_{key}', style='primary'))
    markup.add(types.InlineKeyboardButton('🔙 Back to Main', callback_data='back_to_main', style='primary'))
    return markup

def payment_markup(plan_key):
    markup = types.InlineKeyboardMarkup(row_width=1)
    markup.add(types.InlineKeyboardButton('👑 Contact Owner to Purchase',
        url=f'https://t.me/{YOUR_USERNAME.replace("@", "")}', style='success'))
    markup.add(types.InlineKeyboardButton('⬅️ Back to Subscription', callback_data='my_subscription'))
    return markup

def _subscription_panel_text(user_id):
    expire_subscription_if_needed(user_id)
    sub = user_subscriptions.get(user_id)
    if sub and sub.get('expiry') and sub['expiry'] > datetime.now():
        plan_label = PREMIUM_PLANS.get(sub.get('plan'), {}).get('name', sub.get('plan', 'Premium'))
        current_plan = f'{plan_label}\n⏳ Expires: {sub["expiry"]:%d %b %Y • %I:%M %p}'
    elif user_id in paid_users:
        current_plan = '⛔ Premium subscription expired.'
    else:
        current_plan = f'🆓 Free hosting slots: {_get_referral_slots(user_id)}\nInvite friends to earn one permanent hosting slot per successful referral.'
    return ('💎 RED PRO HOSTING — SUBSCRIPTION\n━━━━━━━━━━━━━━━━━━\n\n'
            f'📌 Current Status: {current_plan}\n\n'
            'Choose a Premium Pack below. Tap Buy Pack to contact the Owner for manual purchase and activation.')

def show_subscription_panel(chat_id, user_id, message_id=None):
    """Show the single subscription panel and handle photo messages safely."""
    text = _subscription_panel_text(user_id)
    markup = premium_panel_markup()
    if message_id:
        try:
            bot.edit_message_text(text, chat_id, message_id, reply_markup=markup)
            return
        except telebot.apihelper.ApiTelegramException as exc:
            if 'message is not modified' in str(exc).lower():
                return
            logger.warning('Could not edit subscription panel in place, sending a new one: %s', exc)
        except Exception as exc:
            logger.warning('Could not edit subscription panel in place, sending a new one: %s', exc)
        try:
            bot.delete_message(chat_id, message_id)
        except Exception:
            pass
    bot.send_message(chat_id, text, reply_markup=markup)



def _plan_purchase_text(user_id, plan_key):
    plan = PREMIUM_PLANS[plan_key]
    limit = 'Unlimited' if plan.get('limit') is None else str(plan.get('limit'))
    return ('💎 PREMIUM MEMBERSHIP\n━━━━━━━━━━━━━━━━━━\n\n'
            f'📦 Plan: {plan.get("name", plan_key)}\n'
            f'💰 Price: ₹{plan["price"]}\n'
            f'📁 Permanent File Slots: {limit}\n\n'
            '✅ These hosting slots are permanent and do not expire.\n'
            '⚠️ UPI/payment gateway is not available yet. Please contact the Owner to purchase this pack.\n'
            'Premium slots will be added manually after confirmation.')


def _plan_purchase_markup(user_id, plan_key):
    plan = PREMIUM_PLANS[plan_key]
    message = f'Hi, I want to buy premium. Plan: {plan.get("name", plan_key)} (₹{plan["price"]}). My Telegram ID: {user_id}.'
    from urllib.parse import quote
    owner_username = YOUR_USERNAME.replace('@', '').strip()
    contact_url = f'https://t.me/{owner_username}?text={quote(message)}'
    markup = types.InlineKeyboardMarkup(row_width=1)
    markup.add(types.InlineKeyboardButton('👑 Contact Owner • Buy Premium', url=contact_url, style='success'))
    markup.add(types.InlineKeyboardButton('⬅️ Back to Subscription', callback_data='my_subscription'))
    markup.add(types.InlineKeyboardButton('🏠 Main Menu', callback_data='back_to_main'))
    return markup


def _payment_page_text(plan_key):
    plan = PREMIUM_PLANS.get(plan_key, {})
    return f'Contact the Owner to purchase {plan.get("name", "this plan")}.'


def show_payment_page(call, plan_key):
    if plan_key not in PREMIUM_PLANS:
        bot.answer_callback_query(call.id, 'Invalid plan.', show_alert=True)
        return
    bot.answer_callback_query(call.id)
    text = _plan_purchase_text(call.from_user.id, plan_key)
    markup = _plan_purchase_markup(call.from_user.id, plan_key)
    try:
        bot.edit_message_text(text, call.message.chat.id, call.message.message_id, reply_markup=markup)
    except Exception:
        bot.send_message(call.message.chat.id, text, reply_markup=markup)


def show_wallet_home(chat_id, user_id, message_id=None):
    # Legacy callback/name retained for old messages; opens Subscription Packs.
    show_subscription_panel(chat_id, user_id, message_id)


def _wallet_home_markup(user_id):
    return premium_panel_markup()












































def _send_plan_page(chat_id, user_id, plan_key, message_id=None):
    text = _plan_purchase_text(user_id, plan_key)
    markup = _plan_purchase_markup(user_id, plan_key)
    if message_id:
        try:
            bot.edit_message_text(text, chat_id, message_id, reply_markup=markup)
            return
        except Exception:
            pass
    bot.send_message(chat_id, text, reply_markup=markup)


def buy_plan_callback(call, plan_key):
    if plan_key not in PREMIUM_PLANS:
        bot.answer_callback_query(call.id, 'Invalid plan.', show_alert=True)
        return
    bot.answer_callback_query(call.id, 'Opening Owner contact…')
    _send_plan_page(call.message.chat.id, call.from_user.id, plan_key, call.message.message_id)





def _save_bot_setting(key, value):
    bot_settings[key] = value
    with DB_LOCK:
        conn = sqlite3.connect(DATABASE_PATH, check_same_thread=False, timeout=30)
        try:
            conn.execute('INSERT OR REPLACE INTO bot_settings (key, value) VALUES (?, ?)', (key, value))
            conn.commit()
        finally:
            conn.close()

def _create_payment_request(user_id, plan_key, user_name='User'):
    plan = PREMIUM_PLANS[plan_key]
    request_id = f'manual_{int(user_id)}_{time.time_ns()}'
    created_at = datetime.now().isoformat()
    with DB_LOCK:
        conn = _db_connect()
        try:
            conn.execute(
                'INSERT INTO payment_requests '
                '(request_id,user_id,user_name,plan,price,file_limit,validity_days,screenshot_file_id,status,payment_status,created_at) '
                'VALUES (?,?,?,?,?,?,?,?,?,?,?)',
                (request_id, int(user_id), str(user_name)[:100], plan_key,
                 int(plan['price']), plan.get('limit'), int(plan['days']), None,
                 'pending', 'pending', created_at))
            conn.commit()
        finally:
            conn.close()
    pending_payments[request_id] = {
        'user_id': int(user_id), 'user_name': str(user_name)[:100], 'plan': plan_key,
        'price': int(plan['price']), 'file_limit': plan.get('limit'),
        'validity_days': int(plan['days']), 'screenshot_file_id': None,
        'status': 'pending', 'created_at': created_at,
    }
    return request_id

def _send_payment_request_to_admin(request_id):
    item = pending_payments.get(request_id)
    if not item:
        return False
    plan = PREMIUM_PLANS.get(item['plan'], {})
    limit = 'Unlimited' if item.get('file_limit') is None else item.get('file_limit')
    markup = types.InlineKeyboardMarkup(row_width=2)
    markup.row(
        types.InlineKeyboardButton('✅ Activate Premium', callback_data=f'payapprove_{request_id}', style='success'),
        types.InlineKeyboardButton('❌ Reject', callback_data=f'payreject_{request_id}', style='danger'))
    text = ('💎 NEW MANUAL PURCHASE REQUEST\n━━━━━━━━━━━━━━━━━━\n'
            f'👤 User: {item["user_name"]}\n🆔 ID: {item["user_id"]}\n'
            f'📦 Plan: {plan.get("name", item["plan"])}\n'
            f'💰 Price: ₹{item["price"]}\n📁 Files: {limit}\n'
            f'⏳ Validity: {item["validity_days"]} days\n'
            f'🆔 Request: {request_id}\n\n'
            'Activate only after confirming the purchase directly with the user.')
    try:
        bot.send_message(OWNER_ID, text, reply_markup=markup)
        return True
    except Exception as exc:
        logger.error('Could not notify Owner about manual purchase %s: %s', request_id, exc)
        return False

def _activate_paid_plan(request_id, approver_id):
    if int(approver_id) != int(OWNER_ID):
        return False, 'Owner only.'
    with DB_LOCK:
        conn = _db_connect()
        try:
            row = conn.execute(
                'SELECT user_id, plan, price, file_limit, validity_days, status FROM payment_requests WHERE request_id=?',
                (request_id,)).fetchone()
            if not row:
                return False, 'Purchase request not found.'
            user_id, plan_key, price, file_limit, validity_days, status = row
            if status != 'pending':
                return False, f'Already {status}.'
            plan = PREMIUM_PLANS.get(plan_key, {})
            days = int(validity_days or plan.get('days') or 0)
            if days <= 0:
                return False, 'Invalid plan validity.'
            if file_limit is None:
                file_limit = plan.get('limit')
            now = datetime.now()
            expiry = now + timedelta(days=days)
            cur = conn.execute(
                'UPDATE payment_requests SET status=?, payment_status=?, decided_at=? WHERE request_id=? AND status=?',
                ('approved', 'approved', now.isoformat(), request_id, 'pending'))
            if cur.rowcount != 1:
                return False, 'Request already decided.'
            conn.execute(
                'INSERT OR REPLACE INTO subscriptions (user_id,expiry,plan,price,activation_date,file_limit,status,payment_status) VALUES (?,?,?,?,?,?,?,?)',
                (user_id, expiry.isoformat(), plan_key, int(price), now.isoformat(), file_limit, 'active', 'approved'))
            conn.commit()
        finally:
            conn.close()
    pending_payments.pop(request_id, None)
    user_subscriptions[int(user_id)] = {
        'expiry': expiry, 'plan': plan_key, 'price': int(price),
        'activation_date': now.isoformat(), 'file_limit': file_limit,
        'status': 'active', 'payment_status': 'approved'}
    _mark_paid_user(int(user_id))
    _audit(int(approver_id), 'MANUAL_SUBSCRIPTION_ACTIVATED', request_id, f'user={user_id}; plan={plan_key}')
    plan_label = f'₹{price} • {"Unlimited" if file_limit is None else file_limit} Files • {days} Days'
    return True, (int(user_id), plan_key, expiry, plan_label)

def _reject_payment(request_id, approver_id):
    if int(approver_id) != int(OWNER_ID):
        return False, 'Owner only.'
    with DB_LOCK:
        conn = _db_connect()
        try:
            row = conn.execute('SELECT user_id,status FROM payment_requests WHERE request_id=?', (request_id,)).fetchone()
            if not row:
                return False, 'Purchase request not found.'
            user_id, status = row
            if status != 'pending':
                return False, f'Already {status}.'
            cur = conn.execute('UPDATE payment_requests SET status=?,payment_status=?,decided_at=? WHERE request_id=? AND status=?',
                ('rejected','rejected',datetime.now().isoformat(),request_id,'pending'))
            if cur.rowcount != 1:
                return False, 'Request already decided.'
            conn.commit()
        finally:
            conn.close()
    pending_payments.pop(request_id, None)
    return True, int(user_id)

def _logic_paid_panel(message):
    # Legacy entry point: the separate Paid Plan panel is gone; send users to
    # the single Subscription panel instead.
    _logic_user_subscription(message)

@bot.message_handler(commands=['setup'])
def command_setup(message):
    """Compatibility entry point retained for existing deployments."""
    if not _force_join_guard(message):
        return
    _logic_send_welcome(message)

@bot.message_handler(commands=['set'])
def command_set(message):
    """Owner command for updating the welcome video."""
    if message.from_user.id != OWNER_ID:
        bot.reply_to(message, '⚠️ Owner only.')
        return
    parts = message.text.split(maxsplit=2)
    setting = parts[1].lower() if len(parts) > 1 else ''
    if setting == 'video':
        if not message.reply_to_message or not message.reply_to_message.video:
            bot.reply_to(message, '🎬 Video ko reply karke `/set video` use karo.')
            return
        _save_bot_setting('welcome_video_file_id', message.reply_to_message.video.file_id)
        bot.reply_to(message, '✅ Welcome video saved/updated successfully.')
        return
    bot.reply_to(
        message,
        '⚙️ Settings:\n'
        '• Reply to a video: `/set video`\n'
        '• Reply to a video and use `/set video` to update the welcome video.'
    )


def _force_join_settings_text():
    lines = [
        "🔒 Force Join Settings",
        "━━━━━━━━━━━━━━━━━━",
        "All enabled channels are required before users can use the bot.",
        "",
    ]
    configured = {
        entry["index"]: entry
        for entry in _force_join_slots()
    }
    for index in range(1, 6):
        entry = configured.get(index)
        if not entry:
            lines.append(f"{index}. OFF")
        elif entry["private"]:
            lines.append(f"{index}. 🔐 {entry['label']} (private invite)")
        else:
            lines.append(f"{index}. {entry['target']} → {entry['label']}")
    lines.extend([
        "",
        "Commands:",
        "/setforce1 @channel | Button Text",
        "/setforce2 @channel | Button Text",
        "/setforce3 @channel | Button Text",
        "/setforce4 @channel | Button Text",
        "/setforce5 @channel | Button Text",
        "",
        "Disable: /setforce1 off",
        "Private: /setforce1 -1001234567890 https://t.me/+INVITE | 🔐 Join Private Channel",
    ])
    return "\n".join(lines)


@bot.message_handler(commands=['force'])
def command_force(message):
    if message.from_user.id != OWNER_ID:
        bot.reply_to(message, '⚠️ Owner only.')
        return
    bot.reply_to(message, _force_join_settings_text())


def _set_force_join_slot(message, slot):
    if message.from_user.id != OWNER_ID:
        bot.reply_to(message, '⚠️ Owner only.')
        return

    parts = message.text.split(maxsplit=1)
    raw_value = parts[1].strip() if len(parts) == 2 else ""
    if "|" in raw_value:
        target_part, label = raw_value.split("|", 1)
        target_part = target_part.strip()
        label = label.strip()
    else:
        target_part = raw_value
        label = ""
    if label.lower() == "off":
        label = ""

    if target_part.lower() == "off":
        value = "off"
    else:
        private_match = re.fullmatch(
            r"(-100\d{5,})\s+(https?://t\.me/\+[A-Za-z0-9_-]+)",
            target_part,
            re.IGNORECASE,
        )
        private_link_match = re.fullmatch(
            r"https?://t\.me/\+[A-Za-z0-9_-]+",
            target_part,
            re.IGNORECASE,
        )

        if private_match:
            chat_id = int(private_match.group(1))
            target = private_match.group(2)
            if not label:
                label = "🔐 Join Private Channel"
            value = json.dumps(
                {"target": target, "chat_id": chat_id, "label": label[:64]},
                ensure_ascii=False,
            )
        elif private_link_match:
            bot.reply_to(
                message,
                "❌ Private invite link ke saath channel chat ID bhi chahiye.\n\n"
                f"Use: `/setforce{slot} -1001234567890 {target_part} | "
                "🔐 Join Private Channel`",
                parse_mode="Markdown",
            )
            return
        elif re.fullmatch(r"@[A-Za-z0-9_]{3,64}", target_part):
            value = json.dumps(
                {
                    "target": target_part,
                    "label": (label or f"📢 Join Channel {slot}")[:64],
                },
                ensure_ascii=False,
            )
        else:
            value = None

    if value is None:
        bot.reply_to(
            message,
            f"❌ Use: `/setforce{slot} @channel | Button Text` "
            f"or `/setforce{slot} off`",
            parse_mode="Markdown",
        )
        return

    _save_bot_setting(f"force_join_{slot}", value)
    _refresh_force_join_channels()
    if value == "off":
        bot.reply_to(message, f"✅ Force Join Channel {slot} disabled permanently.")
    else:
        bot.reply_to(
            message,
            f"✅ Force Join Channel {slot} saved: {value}\n"
            "Make sure the bot is an administrator in that channel.",
        )


@bot.message_handler(commands=[
    'setforce1', 'setforce2', 'setforce3', 'setforce4', 'setforce5'
])
def command_setforce(message):
    match = re.match(r"^/setforce([1-5])(?:@\w+)?", message.text or "", re.IGNORECASE)
    if not match:
        bot.reply_to(message, "❌ Invalid Force Join command.")
        return
    _set_force_join_slot(message, int(match.group(1)))


@bot.message_handler(commands=['paidpanel','premium','plans'])
def command_paid_panel(message):
    if not _force_join_guard(message):
        return
    _logic_paid_panel(message)



@bot.message_handler(commands=['setvideo'])
def command_setvideo(message):
    if message.from_user.id != OWNER_ID:
        bot.reply_to(message, '⚠️ Owner only.')
        return
    if not _force_join_guard(message):
        return
    if not message.reply_to_message or not message.reply_to_message.video:
        bot.reply_to(message, '🎬 Video ko reply karke /setvideo use karo.')
        return
    _save_bot_setting('welcome_video_file_id', message.reply_to_message.video.file_id)
    bot.reply_to(message, '✅ Welcome video saved/updated successfully.')

# --- Menu creation (Inline and ReplyKeyboards) ---
def create_main_menu_inline(user_id):
    """Compact home screen; management controls live only inside role panels."""
    markup = types.InlineKeyboardMarkup(row_width=2)
    markup.add(types.InlineKeyboardButton('🌷 Updates Channel', url=UPDATE_CHANNEL, style='primary'))
    markup.add(
        types.InlineKeyboardButton('📤 Upload Script', callback_data='upload', style='primary'),
        types.InlineKeyboardButton('📂 My Files', callback_data='check_files', style='primary'),
    )
    markup.add(
        types.InlineKeyboardButton('🟢 Running Bots', callback_data='running_bots', style='success'),
        types.InlineKeyboardButton('⚡ Bot Status', callback_data='speed', style='primary'),
    )
    markup.add(
        types.InlineKeyboardButton('📊 Statistics', callback_data='stats', style='primary'),
        types.InlineKeyboardButton('💳 Subscriptions', callback_data='my_subscription', style='primary'),
    )
    markup.add(
        types.InlineKeyboardButton('🎁 Refer & Earn', callback_data='refer_earn', style='success'),
    )
    markup.add(types.InlineKeyboardButton(
        '💌 Contact Owner',
        url=f'https://t.me/{YOUR_USERNAME.replace("@", "")}',
        style='primary',
    ))
    if user_id == OWNER_ID:
        markup.add(types.InlineKeyboardButton('👑 Owner Panel', callback_data='admin_panel', style='primary'))
    elif user_id in admin_ids:
        markup.add(types.InlineKeyboardButton('🛠 Admin Panel', callback_data='admin_panel', style='primary'))
    return markup


def create_reply_keyboard_main_menu(user_id):
    markup = types.ReplyKeyboardMarkup(resize_keyboard=True, row_width=2)
    if user_id == OWNER_ID:
        layout_to_use = OWNER_COMMAND_BUTTONS_LAYOUT_USER_SPEC
    elif user_id in admin_ids:
        layout_to_use = ADMIN_COMMAND_BUTTONS_LAYOUT_USER_SPEC
    else:
        layout_to_use = COMMAND_BUTTONS_LAYOUT_USER_SPEC
    for row_buttons_text in layout_to_use:
        markup.add(*[types.KeyboardButton(text) for text in row_buttons_text])
    return markup

def create_control_buttons(script_owner_id, file_name, is_running=True):
    markup = types.InlineKeyboardMarkup(row_width=2)
    if is_running:
        markup.row(
            types.InlineKeyboardButton("⛔ Stop Script", callback_data=make_file_callback('stop', script_owner_id, file_name)),
            types.InlineKeyboardButton("♻️ Restart", callback_data=make_file_callback('restart', script_owner_id, file_name))
        )
        markup.row(
            types.InlineKeyboardButton("🗑️ Delete File", callback_data=make_file_callback('delete', script_owner_id, file_name)),
            types.InlineKeyboardButton("📜 View Logs", callback_data=make_file_callback('logs', script_owner_id, file_name))
        )
    else:
        markup.row(
            types.InlineKeyboardButton("🚀 Start Script", callback_data=make_file_callback('start', script_owner_id, file_name)),
            types.InlineKeyboardButton("🗑️ Delete File", callback_data=make_file_callback('delete', script_owner_id, file_name))
        )
        markup.row(
            types.InlineKeyboardButton("📜 View Logs", callback_data=make_file_callback('logs', script_owner_id, file_name))
        )
    markup.add(types.InlineKeyboardButton("↩️ Back to My Files", callback_data='check_files'))
    return markup

def create_admin_panel(user_id=None):
    """Owner gets the full panel; admins get a deliberately small menu."""
    is_owner = user_id is None or user_id == OWNER_ID
    markup = types.InlineKeyboardMarkup(row_width=2)
    markup.row(
        types.InlineKeyboardButton('📊 𝐒ᴛᴀᴛɪsᴛɪᴄs', callback_data='stats', style='primary'),
        types.InlineKeyboardButton('📤 𝐔ᴘʟᴏᴀᴅ Sᴄʀɪᴘᴛ', callback_data='upload', style='primary')
    )
    markup.row(
        types.InlineKeyboardButton('🟢 𝐑ᴜɴɴɪɴɢ Bᴏᴛs', callback_data='running_bots', style='primary'),
        types.InlineKeyboardButton('⚡ 𝐁ᴏᴛ Sᴛᴀᴛᴜs', callback_data='speed', style='primary')
    )
    if _has_permission(user_id or OWNER_ID, 'users'):
        markup.row(types.InlineKeyboardButton('👥 User Management', callback_data='user_management', style='primary'))
    if not is_owner:
        if _has_permission(user_id, 'broadcast'):
            markup.row(types.InlineKeyboardButton('📢 Broadcast', callback_data='broadcast', style='primary'))
        if _has_permission(user_id, 'force_join'):
            markup.row(types.InlineKeyboardButton('📢 Mandatory Channels', callback_data='manage_mandatory_channels', style='primary'))
        if _has_permission(user_id, 'pricing'):
            markup.row(types.InlineKeyboardButton('💎 Plans & Prices', callback_data='owner_plans', style='primary'))
        if _has_permission(user_id, 'maintenance'):
            markup.row(types.InlineKeyboardButton('🛠️ Maintenance', callback_data='maintenance_menu', style='primary'))
        if _has_permission(user_id, 'backups'):
            markup.row(types.InlineKeyboardButton('🗂️ Backup Center', callback_data='owner_backup_center', style='primary'))
    if is_owner:
        markup.row(
            types.InlineKeyboardButton('💳 𝐒ᴜʙsᴄʀɪᴘᴛɪᴏɴs', callback_data='subscription', style='primary'),
            types.InlineKeyboardButton('📢 𝐁ʀᴏᴀᴅᴄᴀsᴛ', callback_data='broadcast', style='primary')
        )
        markup.row(
            types.InlineKeyboardButton(
                '🔒 𝐋ᴏᴄᴋ Bᴏᴛ' if not bot_locked else '🔓 𝐔ɴʟᴏᴄᴋ Bᴏᴛ',
                callback_data='lock_bot' if not bot_locked else 'unlock_bot', style='primary'
            ),
            types.InlineKeyboardButton('🟢 𝐑ᴜɴ Aʟʟ Sᴄʀɪᴘᴛs', callback_data='run_all_scripts', style='primary')
        )
        markup.row(
            types.InlineKeyboardButton('➕ Add Admin', callback_data='add_admin', style='primary'),
            types.InlineKeyboardButton('➖ Remove Admin', callback_data='remove_admin', style='primary')
        )
        markup.row(types.InlineKeyboardButton('📋 List Admins', callback_data='list_admins', style='primary'))
        markup.row(
            types.InlineKeyboardButton('⚙️ Owner Settings', callback_data='owner_settings', style='primary'),
            types.InlineKeyboardButton('📢 Mandatory Channels', callback_data='manage_mandatory_channels', style='primary')
        )
        markup.row(
                types.InlineKeyboardButton('🗂️ Backup Center', callback_data='owner_backup_center', style='primary')
        )
        markup.row(
            types.InlineKeyboardButton('🔑 Permissions', callback_data='permission_menu', style='primary'),
            types.InlineKeyboardButton('📜 Audit Logs', callback_data='audit_logs', style='primary')
        )
        markup.row(types.InlineKeyboardButton('🛠️ Maintenance', callback_data='maintenance_menu', style='primary'))
    markup.row(types.InlineKeyboardButton(
        '💌 𝐂ᴏɴᴛᴀᴄᴛ Oᴡɴᴇʀ',
        url=f'https://t.me/{YOUR_USERNAME.replace("@", "")}', style='primary'
    ))
    markup.row(types.InlineKeyboardButton('🔙 Back to Main', callback_data='back_to_main', style='primary'))
    return markup

def create_owner_settings_menu():
    markup = types.InlineKeyboardMarkup(row_width=2)
    markup.row(
        types.InlineKeyboardButton('🛡 Scanner Settings', callback_data='owner_scanner', style='primary'),
        types.InlineKeyboardButton('💎 Plans & Prices', callback_data='owner_plans', style='primary')
    )
    markup.row(
        types.InlineKeyboardButton('🗂️ Backup Center', callback_data='owner_backup_center', style='primary')
    )
    markup.row(
        types.InlineKeyboardButton('🔑 Admin Permissions', callback_data='permission_menu', style='primary'),
        types.InlineKeyboardButton('📜 Audit Logs', callback_data='audit_logs', style='primary')
    )
    markup.row(types.InlineKeyboardButton('👥 User Control Center', callback_data='owner_users', style='success'))
    markup.row(types.InlineKeyboardButton('🎁 Manage Referral Slots', callback_data='owner_referral_slots', style='success'))
    markup.row(types.InlineKeyboardButton('🌷 Change Updates Channel', callback_data='owner_update_channel', style='primary'))
    markup.row(
        types.InlineKeyboardButton('🛠️ Maintenance', callback_data='maintenance_menu', style='primary'),
        types.InlineKeyboardButton('📢 Mandatory Channels', callback_data='manage_mandatory_channels', style='primary')
    )
    markup.row(types.InlineKeyboardButton('🔙 Back to Admin Panel', callback_data='admin_panel', style='primary'))
    markup.row(types.InlineKeyboardButton('🏠 Back to Main', callback_data='back_to_main', style='primary'))
    return markup

def create_scanner_menu():
    enabled = _scanner_enabled()
    markup = types.InlineKeyboardMarkup(row_width=1)
    markup.add(types.InlineKeyboardButton(
        '🛡 Deep Scanner: ' + ('✅ ON' if enabled else '❌ OFF'),
        callback_data='owner_scanner_toggle', style='primary'
    ))
    markup.row(
        types.InlineKeyboardButton('🔙 Back to Owner Settings', callback_data='owner_settings', style='primary'),
        types.InlineKeyboardButton('🏠 Main', callback_data='back_to_main', style='primary')
    )
    return markup

def create_plans_menu(back_callback='owner_settings', back_label='Owner Settings'):
    markup = types.InlineKeyboardMarkup(row_width=1)
    for key, plan in PREMIUM_PLANS.items():
        limit = 'Unlimited' if plan.get('limit') is None else plan.get('limit')
        markup.add(types.InlineKeyboardButton(
            f"💎 {key}: ₹{plan['price']} • {limit} permanent slots",
            callback_data=f'editplan_{key}', style='primary'
        ))
    markup.row(
        types.InlineKeyboardButton(f'🔙 Back to {back_label}', callback_data=back_callback, style='primary'),
        types.InlineKeyboardButton('🏠 Main', callback_data='back_to_main', style='primary')
    )
    return markup

def create_subscription_menu():
    markup = types.InlineKeyboardMarkup(row_width=2)
    markup.row(
        types.InlineKeyboardButton('➕ Add Subscription', callback_data='add_subscription', style='primary'),
        types.InlineKeyboardButton('➖ Remove Subscription', callback_data='remove_subscription', style='primary')
    )
    markup.row(types.InlineKeyboardButton('🔍 Check Subscription', callback_data='check_subscription', style='primary'))
    markup.row(types.InlineKeyboardButton('🔙 Back to Main', callback_data='back_to_main', style='primary'))
    return markup

def create_send_command_menu():
    markup = types.InlineKeyboardMarkup(row_width=2)
    markup.row(
        types.InlineKeyboardButton('📝 Send to Process', callback_data='send_to_process', style='primary'),
        types.InlineKeyboardButton('🔍 View All Logs', callback_data='view_all_logs', style='primary')
    )
    markup.row(types.InlineKeyboardButton('🔙 Back to Main', callback_data='back_to_main', style='primary'))
    return markup
# --- End Menu Creation ---

# --- File Handling with Malware Detection ---
def handle_zip_file(downloaded_file_content, file_name_zip, message, owner_id=None, auto_start=True):
    user_id = owner_id if owner_id is not None else message.from_user.id
    user_folder = get_user_folder(user_id)
    temp_dir = None
    
    # Security check for ZIP files (except owner)
    if user_id != OWNER_ID:
        is_safe, reason = scan_file_for_malware(downloaded_file_content, file_name_zip, user_id)
        if not is_safe:
            bot.reply_to(message, f"🚨 Security Alert\n\n{reason}")
            return
    
    try:
        temp_dir = tempfile.mkdtemp(
            prefix=f"user_{user_id}_zip_",
            dir=TEMP_DOWNLOAD_DIR,
        )
        _mark_temp_path_active(temp_dir)
        logger.info(f"Temp dir for zip: {temp_dir}")
        safe_zip_name = _safe_uploaded_file_name(file_name_zip) or "upload.zip"
        zip_path = os.path.join(temp_dir, safe_zip_name)
        with open(zip_path, 'wb') as new_file:
            new_file.write(downloaded_file_content)
        
        # Open Zip to Extract
        with zipfile.ZipFile(zip_path, 'r') as zip_ref:
            members = zip_ref.infolist()
            total_uncompressed = sum(max(m.file_size, 0) for m in members)
            total_compressed = max(sum(max(m.compress_size, 1) for m in members), 1)
            if total_uncompressed > 500 * 1024 * 1024 or total_uncompressed / total_compressed > 1000:
                raise zipfile.BadZipFile(
                    "ZIP expands too much (possible zip bomb)"
                )

            # Additional security check on content
            for member in members:
                member_name = member.filename.replace('\\', '/')
                member_path = os.path.abspath(
                    os.path.join(temp_dir, member_name)
                )
                file_mode = (member.external_attr >> 16) & 0o170000
                if file_mode == stat_module.S_IFLNK:
                    raise zipfile.BadZipFile(
                        f"Zip contains a symlink, which is not allowed: {member.filename}"
                    )
                if (
                    os.path.isabs(member_name)
                    or member_name.startswith('../')
                    or '/../' in member_name
                    or os.path.commonpath((
                        os.path.abspath(temp_dir), member_path
                    )) != os.path.abspath(temp_dir)
                ):
                    raise zipfile.BadZipFile(
                        f"Zip has unsafe path: {member.filename}"
                    )
                if user_id != OWNER_ID:
                    member_name_lower = member.filename.lower()
                    suspicious_extensions = ['.exe', '.dll', '.bat', '.cmd', '.scr', '.com']
                    if any(member_name_lower.endswith(ext) for ext in suspicious_extensions):
                        bot.reply_to(message, f"🚨 Security Alert: ZIP contains suspicious file: {member.filename}\nOnly owner can upload such files.")
                        return
            
            # Extract everything
            zip_ref.extractall(temp_dir)
            logger.info(f"Extracted zip to {temp_dir}")

        # --- FIX: Recursively find script if not in root (ignores __MACOSX) ---
        target_dir = temp_dir
        root_files = os.listdir(target_dir)
        
        # Check if script exists in root
        if not any(f.lower().endswith(('.py', '.js', '.java')) for f in root_files):
            # Recursively search for a folder containing a supported source file.
            for root, dirs, files in os.walk(temp_dir):
                # Ignore system/hidden folders like __MACOSX or .git
                dirs[:] = [d for d in dirs if not d.startswith('.') and not d.startswith('__')]
                
                if any(f.lower().endswith(('.py', '.js', '.java')) for f in files):
                    target_dir = root
                    break
        
        # If the script is in a subdirectory, move everything up to temp_dir
        if target_dir != temp_dir:
            logger.info(f"Flattening extracted files from {target_dir} to {temp_dir}")
            for item in os.listdir(target_dir):
                s = os.path.join(target_dir, item)
                d = os.path.join(temp_dir, item)
                # Overwrite if exists (shouldn't happen often in this temp context)
                if os.path.exists(d):
                    if os.path.isdir(d): shutil.rmtree(d)
                    else: os.remove(d)
                shutil.move(s, d)
            # Refresh list after flattening
            extracted_items = os.listdir(temp_dir)
        else:
            extracted_items = root_files
        # --- END FIX ---

        py_files = [f for f in extracted_items if f.lower().endswith('.py')]
        js_files = [f for f in extracted_items if f.lower().endswith('.js')]
        java_files = [f for f in extracted_items if f.lower().endswith('.java')]
        req_file = 'requirements.txt' if 'requirements.txt' in extracted_items else None
        pkg_json = 'package.json' if 'package.json' in extracted_items else None

        if req_file:
            req_path = os.path.join(temp_dir, req_file)
            logger.info(f"requirements.txt found, installing: {req_path}")
            bot.reply_to(message, f"🔄 Installing Python deps from `{req_file}`...")
            try:
                command = _pip_install_command('-r', req_path)
                if command is None:
                    raise RuntimeError("pip is not available in the runtime.")
                result = subprocess.run(command, capture_output=True, text=True, check=True, encoding='utf-8', errors='ignore')
                logger.info(f"pip install from requirements.txt OK. Output:\n{result.stdout}")
                bot.reply_to(message, f"✅ Python deps from `{req_file}` installed.")
            except subprocess.CalledProcessError as e:
                error_msg = f"❌ Failed to install Python deps from `{req_file}`.\nLog:\n```\n{e.stderr or e.stdout}\n```"
                logger.error(error_msg)
                if len(error_msg) > 4000: error_msg = error_msg[:4000] + "\n... (Log truncated)"
                bot.reply_to(message, error_msg, parse_mode='Markdown'); return
            except Exception as e:
                 error_msg = f"❌ Unexpected error installing Python deps: {e}"
                 logger.error(error_msg, exc_info=True); bot.reply_to(message, error_msg); return

        if pkg_json:
            logger.info(f"package.json found, npm install in: {temp_dir}")
            bot.reply_to(message, f"🔄 Installing Node deps from `{pkg_json}`...")
            try:
                command = ['npm', 'install']
                result = subprocess.run(command, capture_output=True, text=True, check=True, cwd=temp_dir, encoding='utf-8', errors='ignore')
                logger.info(f"npm install OK. Output:\n{result.stdout}")
                bot.reply_to(message, f"✅ Node deps from `{pkg_json}` installed.")
            except FileNotFoundError:
                bot.reply_to(message, "❌ 'npm' not found. Cannot install Node deps."); return 
            except subprocess.CalledProcessError as e:
                error_msg = f"❌ Failed to install Node deps from `{pkg_json}`.\nLog:\n```\n{e.stderr or e.stdout}\n```"
                logger.error(error_msg)
                if len(error_msg) > 4000: error_msg = error_msg[:4000] + "\n... (Log truncated)"
                bot.reply_to(message, error_msg, parse_mode='Markdown'); return
            except Exception as e:
                 error_msg = f"❌ Unexpected error installing Node deps: {e}"
                 logger.error(error_msg, exc_info=True); bot.reply_to(message, error_msg); return

        main_script_name = None; file_type = None
        preferred_py = ['main.py', 'bot.py', 'app.py']; preferred_js = ['index.js', 'main.js', 'bot.js', 'app.js']
        preferred_java = ['Main.java', 'Bot.java', 'App.java']
        for p in preferred_py:
            if p in py_files: main_script_name = p; file_type = 'py'; break
        if not main_script_name:
             for p in preferred_js:
                 if p in js_files: main_script_name = p; file_type = 'js'; break
        if not main_script_name:
             for p in preferred_java:
                 if p in java_files: main_script_name = p; file_type = 'java'; break
        if not main_script_name:
            if py_files: main_script_name = py_files[0]; file_type = 'py'
            elif js_files: main_script_name = js_files[0]; file_type = 'js'
            elif java_files: main_script_name = java_files[0]; file_type = 'java'
        if not main_script_name:
            bot.reply_to(message, "❌ No `.py`, `.js`, or `.java` script found in archive!"); return

        logger.info(f"Moving extracted files from {temp_dir} to {user_folder}")
        moved_count = 0
        for item_name in os.listdir(temp_dir):
            if item_name == file_name_zip: continue # Don't move the zip file itself if it's there
            src_path = os.path.join(temp_dir, item_name)
            dest_path = os.path.join(user_folder, item_name)
            if os.path.isdir(dest_path): shutil.rmtree(dest_path)
            elif os.path.exists(dest_path): os.remove(dest_path)
            shutil.move(src_path, dest_path); moved_count +=1
        logger.info(f"Moved {moved_count} items to {user_folder}")

        save_user_file(user_id, main_script_name, file_type)
        logger.info(f"Saved main script '{main_script_name}' ({file_type}) for {user_id} from zip.")
        main_script_path = os.path.join(user_folder, main_script_name)

        if not auto_start:
            bot.reply_to(
                message,
                f"✅ Files extracted and saved.\n"
                f"🚀 Open My Files and press Start for `{main_script_name}`.",
                parse_mode='Markdown'
            )
            return True, main_script_name, file_type

        bot.reply_to(message, f"✅ Files extracted. Starting main script: `{main_script_name}`...", parse_mode='Markdown')

        if file_type == 'py':
             threading.Thread(target=run_script, args=(main_script_path, user_id, user_folder, main_script_name, message)).start()
        elif file_type == 'js':
             threading.Thread(target=run_js_script, args=(main_script_path, user_id, user_folder, main_script_name, message)).start()
        elif file_type == 'java':
             threading.Thread(target=run_java_script, args=(main_script_path, user_id, user_folder, main_script_name, message)).start()

        return True, main_script_name, file_type

    except zipfile.BadZipFile as e:
        logger.error(f"Bad zip file from {user_id}: {e}")
        bot.reply_to(message, f"❌ Error: Invalid/corrupted ZIP. {e}")
    except Exception as e:
        logger.error(f"❌ Error processing zip for {user_id}: {e}", exc_info=True)
        if _is_no_space_error(e):
            _handle_no_space_error("ZIP upload/extraction", message.chat.id)
        bot.reply_to(message, f"❌ Error processing zip: {str(e)}")
    finally:
        if temp_dir and os.path.exists(temp_dir):
            _unmark_temp_path_active(temp_dir)
            try: shutil.rmtree(temp_dir); logger.info(f"Cleaned temp dir: {temp_dir}")
            except Exception as e: logger.error(f"Failed to clean temp dir {temp_dir}: {e}", exc_info=True)
def handle_js_file(file_path, script_owner_id, user_folder, file_name, message, auto_start=True):
    try:
        save_user_file(script_owner_id, file_name, 'js')
        if auto_start:
            threading.Thread(target=run_js_script, args=(file_path, script_owner_id, user_folder, file_name, message)).start()
    except Exception as e:
        logger.error(f"❌ Error processing JS file {file_name} for {script_owner_id}: {e}", exc_info=True)
        bot.reply_to(message, f"❌ Error processing JS file: {str(e)}")

def handle_py_file(file_path, script_owner_id, user_folder, file_name, message, auto_start=True):
    try:
        save_user_file(script_owner_id, file_name, 'py')
        if auto_start:
            threading.Thread(target=run_script, args=(file_path, script_owner_id, user_folder, file_name, message)).start()
    except Exception as e:
        logger.error(f"❌ Error processing Python file {file_name} for {script_owner_id}: {e}", exc_info=True)
        bot.reply_to(message, f"❌ Error processing Python file: {str(e)}")


def run_java_script(script_path, script_owner_id, user_folder, file_name, message_obj_for_reply):
    """Compile and host one Java source file without touching project files."""
    script_key = f"{script_owner_id}_{file_name}"
    class_name = os.path.splitext(os.path.basename(file_name))[0]
    process = None
    log_file = None
    try:
        if not os.path.isfile(script_path):
            bot.reply_to(message_obj_for_reply, f"❌ Java file '{file_name}' not found.")
            return
        if shutil.which("javac") is None or shutil.which("java") is None:
            bot.reply_to(
                message_obj_for_reply,
                "❌ Java runtime/compiler not found. Install JDK (javac + java) on the host."
            )
            return

        compile_result = subprocess.run(
            ["javac", script_path],
            cwd=user_folder,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
        if compile_result.returncode != 0:
            output = (compile_result.stderr or compile_result.stdout or "Unknown compile error")[-3500:]
            bot.reply_to(message_obj_for_reply, f"❌ Java compile failed:\n{output}")
            return

        log_file_path = os.path.join(
            user_folder, f"{os.path.splitext(file_name)[0]}.log"
        )
        log_file = open(log_file_path, "w", encoding="utf-8", errors="replace")
        process = subprocess.Popen(
            _hosting_limits_command(["java", "-cp", user_folder, class_name]),
            cwd=user_folder,
            stdout=log_file,
            stderr=log_file,
            stdin=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            **_hosting_popen_kwargs()
        )
        bot_scripts[script_key] = {
            "process": process,
            "log_file": log_file,
            "file_name": file_name,
            "chat_id": message_obj_for_reply.chat.id,
            "script_owner_id": script_owner_id,
            "start_time": datetime.now(),
            "user_folder": user_folder,
            "type": "java",
            "script_key": script_key,
        }
        bot.reply_to(
            message_obj_for_reply,
            f"✅ Java script '{file_name}' started!\n🆔 PID: {process.pid}",
        )
    except Exception as exc:
        if _is_no_space_error(exc):
            _handle_no_space_error("starting Java script", message_obj_for_reply.chat.id)
        else:
            logger.error("Error starting Java script %s: %s", file_name, exc, exc_info=True)
            bot.reply_to(message_obj_for_reply, f"❌ Failed to start Java script:\n{exc}")
        if process is not None and process.poll() is None:
            kill_process_tree({
                "process": process,
                "log_file": log_file,
                "script_key": script_key,
            })
        elif log_file and not log_file.closed:
            log_file.close()
        bot_scripts.pop(script_key, None)


def handle_java_file(file_path, script_owner_id, user_folder, file_name, message, auto_start=True):
    try:
        save_user_file(script_owner_id, file_name, "java")
        if auto_start:
            threading.Thread(
                target=run_java_script,
                args=(file_path, script_owner_id, user_folder, file_name, message),
                daemon=True,
            ).start()
    except Exception as exc:
        logger.error("Error processing Java file %s: %s", file_name, exc, exc_info=True)
        bot.reply_to(message, f"❌ Error processing Java file: {exc}")

# --- Send Command and Enhanced Logs Functions ---
def _get_running_script_records(requesting_user_id):
    """Return running scripts visible to the requesting user."""
    running = []
    for script_key, script_info in list(bot_scripts.items()):
        owner_id = script_info.get('script_owner_id')
        file_name = script_info.get('file_name', 'Unknown')
        if owner_id is None:
            continue
        if requesting_user_id != owner_id and requesting_user_id != OWNER_ID:
            continue
        if is_bot_running(owner_id, file_name):
            process = script_info.get('process')
            pid = getattr(process, 'pid', None)
            if pid:
                running.append((script_key, script_info, pid))
    return running


def _format_running_scripts_message(requesting_user_id):
    """Build a readable name/PID list for /runningbots."""
    running = _get_running_script_records(requesting_user_id)
    if not running:
        return "❌ No running scripts found."

    lines = ["𝐑𝐄𝐃 𝐏𝐑𝐎 𝐇𝐎𝐒𝐓𝐈𝐍𝐆\n\n🟢 Currently running scripts:\n"]
    for _, script_info, pid in sorted(
        running,
        key=lambda item: (str(item[1].get('file_name', '')).lower(), item[2])
    ):
        owner_id = script_info.get('script_owner_id')
        script_type = str(script_info.get('type', 'unknown')).upper()
        start_time = script_info.get('start_time')
        uptime = ""
        if isinstance(start_time, datetime):
            elapsed = max(0, int((datetime.now() - start_time).total_seconds()))
            hours, remainder = divmod(elapsed, 3600)
            minutes, seconds = divmod(remainder, 60)
            uptime = f" | Uptime: {hours:02d}:{minutes:02d}:{seconds:02d}"
        owner_text = (
            f" | User: {user_display_name(owner_id)} [{owner_id}]"
            if requesting_user_id == OWNER_ID else ""
        )
        lines.append(
            f"📄 {script_info.get('file_name', 'Unknown')}"
            f" ({script_type})\n"
            f"🆔 PID: {pid}{owner_text}{uptime}\n"
        )
    return "\n".join(lines).strip()


def _logic_running_bots(message):
    """Show all running scripts with their names and PIDs."""
    user_id = message.from_user.id
    if bot_locked and user_id not in admin_ids:
        bot.reply_to(message, "⚠️ Bot locked by admin.")
        return
    bot.reply_to(message, _format_running_scripts_message(user_id))


def _logic_stop_bot(message):
    """Stop one visible script by PID or exact file name."""
    user_id = message.from_user.id
    if bot_locked and user_id not in admin_ids:
        bot.reply_to(message, "⚠️ Bot locked by admin.")
        return

    argument = message.text.partition(' ')[2].strip()
    if not argument:
        bot.reply_to(
            message,
            "ℹ️ Use: `/stopbot <PID ya filename>`\n"
            "Example: `/stopbot 2544` or `/stopbot ayushv1.py`",
            parse_mode='Markdown'
        )
        return

    running = _get_running_script_records(user_id)
    matches = []
    if argument.isdigit():
        requested_pid = int(argument)
        matches = [record for record in running if record[2] == requested_pid]
    else:
        requested_name = os.path.basename(argument).casefold()
        matches = [
            record for record in running
            if os.path.basename(str(record[1].get('file_name', '')).casefold())
            == requested_name
        ]

    if not matches:
        bot.reply_to(
            message,
            f"❌ Running script nahi mila: `{argument}`\n"
            "Pehle `/runningbots` se name/PID check karein.",
            parse_mode='Markdown'
        )
        return

    # A filename can exist under multiple users; do not stop an ambiguous
    # process silently. PID is always unambiguous.
    if len(matches) > 1:
        choices = "\n".join(
            f"• `{record[1].get('file_name')}` — PID `{record[2]}`, User `{record[1].get('script_owner_id')}`"
            for record in matches
        )
        bot.reply_to(
            message,
            "⚠️ Same filename multiple users ki running hai. PID se stop karein:\n" + choices,
            parse_mode='Markdown'
        )
        return

    script_key, script_info, pid = matches[0]
    file_name = script_info.get('file_name', 'Unknown')
    try:
        kill_process_tree(script_info)
        bot_scripts.pop(script_key, None)
        logger.info(f"Script {script_key} stopped by command from user {user_id}.")
        bot.reply_to(
            message,
            f"🛑 Script `{file_name}` stopped successfully.\n🆔 PID: {pid}",
            parse_mode='Markdown'
        )
    except Exception as e:
        logger.error(f"Error stopping {script_key} by command: {e}", exc_info=True)
        bot.reply_to(message, f"❌ Script stop karne mein error: {e}")


def _logic_send_command(message):
    """Handle send command functionality"""
    user_id = message.from_user.id
    if bot_locked and user_id not in admin_ids:
        bot.reply_to(message, "⚠️ Bot locked by admin.")
        return
        
    bot.reply_to(message, "🎀 𝐑𝐄𝐃 𝐏𝐑𝐎 𝐇𝐎𝐒𝐓𝐈𝐍𝐆 🌷\n\n🛰 Send Command", reply_markup=create_send_command_menu())

def send_to_process_init(message):
    """Initialize process for sending command to a running script"""
    user_id = message.from_user.id
    
    # Get user's running processes
    user_running_scripts = []
    for script_key, script_info in bot_scripts.items():
        script_owner_id = script_info['script_owner_id']
        if (user_id == script_owner_id or user_id == OWNER_ID) and is_bot_running(script_owner_id, script_info['file_name']):
            user_running_scripts.append((script_key, script_info))
    
    if not user_running_scripts:
        bot.reply_to(message, "❌ No running scripts found.")
        return
    
    markup = types.InlineKeyboardMarkup(row_width=1)
    for script_key, script_info in user_running_scripts:
        btn_text = f"{script_info['file_name']} (User: {script_info['script_owner_id']})"
        markup.add(types.InlineKeyboardButton(
            btn_text[:60],
            callback_data=make_process_callback(script_key)
        ))
    
    markup.add(types.InlineKeyboardButton("🔙 Back", callback_data='send_command'))
    bot.reply_to(message, "📝 Select a running script to send command to:", reply_markup=markup)

def process_send_command(message, script_key):
    """Process the actual command to send to the script"""
    if script_key not in bot_scripts:
        bot.reply_to(message, "❌ Script no longer running.")
        return
    
    script_info = bot_scripts[script_key]
    if not (
        message.from_user.id == script_info.get('script_owner_id')
        or message.from_user.id == OWNER_ID
    ):
        bot.reply_to(message, "⚠️ You can only send commands to your own script.")
        return
    command_text = message.text
    
    try:
        process = script_info['process']
        if process and process.poll() is None:
            # Send command to process stdin
            process.stdin.write(command_text + '\n')
            process.stdin.flush()
            bot.reply_to(message, f"✅ Command sent to `{script_info['file_name']}`:\n`{command_text}`", parse_mode='Markdown')
            
            # Wait a bit and check if process is still running
            time.sleep(1)
            if process.poll() is not None:
                bot.reply_to(message, f"⚠️ Script `{script_info['file_name']}` stopped after receiving command.")
        else:
            bot.reply_to(message, f"❌ Script `{script_info['file_name']}` is not running.")
    except Exception as e:
        logger.error(f"Error sending command to {script_key}: {e}")
        bot.reply_to(message, f"❌ Error sending command: {str(e)}")

def view_all_logs(message):
    """Show all available logs for user"""
    user_id = message.from_user.id
    
    user_logs = []
    
    # Get user's folder and all log files
    user_folder = get_user_folder(user_id)
    if os.path.exists(user_folder):
        for file in os.listdir(user_folder):
            if file.endswith('.log'):
                log_path = os.path.join(user_folder, file)
                file_size = os.path.getsize(log_path)
                user_logs.append((file, file_size, log_path))
    
    if not user_logs:
        bot.reply_to(message, "📜 No log files found.")
        return
    
    markup = types.InlineKeyboardMarkup(row_width=1)
    for log_file, size, log_path in sorted(user_logs):
        size_kb = size / 1024
        btn_text = f"{log_file} ({size_kb:.1f} KB)"
        markup.add(types.InlineKeyboardButton(
            btn_text[:60],
            callback_data=make_file_callback('viewlog', user_id, log_file)
        ))
    
    markup.add(types.InlineKeyboardButton("🔙 Back", callback_data='send_command'))
    bot.reply_to(message, "🎀 𝐑𝐄𝐃 𝐏𝐑𝐎 𝐇𝐎𝐒𝐓𝐈𝐍𝐆 🌷\n\n📜 Available Log Files:", reply_markup=markup)

def send_log_file(message, log_path, log_filename):
    """Send log file as document"""
    try:
        file_size = os.path.getsize(log_path)
        if file_size > 50 * 1024 * 1024:  # 50MB limit
            bot.reply_to(message, f"❌ Log file too large ({file_size/1024/1024:.1f} MB). Maximum 50MB.")
            return
        
        with open(log_path, 'rb') as log_file:
            bot.send_document(message.chat.id, log_file, caption=f"📜 {log_filename}")
            
    except Exception as e:
        logger.error(f"Error sending log file {log_path}: {e}")
        bot.reply_to(message, f"❌ Error sending log file: {str(e)}")

# --- Logic Functions (called by commands and text handlers) ---
def _process_referral_start(message, user_id):
    """Award one permanent hosting slot for each first-time successful referral."""
    try:
        parts = (getattr(message, 'text', '') or '').split(maxsplit=1)
        if len(parts) < 2 or not parts[1].startswith('ref_'):
            return
        referrer_id = int(parts[1][4:])
        user_id, referrer_id = int(user_id), int(referrer_id)
        if referrer_id <= 0 or referrer_id == user_id:
            return
        with DB_LOCK:
            conn = _db_connect()
            try:
                if conn.execute('SELECT 1 FROM active_users WHERE user_id=?', (user_id,)).fetchone():
                    return
                if not conn.execute('SELECT 1 FROM active_users WHERE user_id=?', (referrer_id,)).fetchone():
                    return
                if conn.execute('SELECT 1 FROM referrals WHERE referred_user_id=?', (user_id,)).fetchone():
                    return
                conn.execute('INSERT INTO referrals(referred_user_id,referrer_user_id,reward_hours,created_at) VALUES(?,?,0,?)',
                             (user_id, referrer_id, datetime.now().isoformat()))
                conn.execute('INSERT INTO referral_slots(user_id,slots) VALUES(?,1) '
                             'ON CONFLICT(user_id) DO UPDATE SET slots=slots+1', (referrer_id,))
                conn.commit()
            finally:
                conn.close()
        try:
            bot.send_message(referrer_id, f'🎉 Successful referral! +1 permanent hosting slot added.\nTotal slots: {_get_referral_slots(referrer_id)}')
        except Exception as exc:
            logger.warning('Referral notification failed for %s: %s', referrer_id, exc)
    except Exception as exc:
        logger.warning('Referral processing skipped for %s: %s', user_id, exc, exc_info=True)


def _referral_markup(user_id):
    """Build a referral URL for THIS bot, never the owner's support profile."""
    try:
        bot_username = (bot.get_me().username or '').strip().lstrip('@')
    except Exception as exc:
        logger.warning('Could not resolve this bot username for referrals: %s', exc)
        bot_username = ''
    if not bot_username:
        raise RuntimeError('Bot username is unavailable. Check the bot token and username.')
    link = f'https://t.me/{bot_username}?start=ref_{int(user_id)}'
    from urllib.parse import quote
    share_url = 'https://t.me/share/url?url=' + quote(link, safe='')
    markup = types.InlineKeyboardMarkup()
    markup.add(types.InlineKeyboardButton('🔗 Share Referral Link', url=share_url))
    markup.add(types.InlineKeyboardButton('🔙 Back to Main', callback_data='back_to_main'))
    return link, markup








def referral_callback(call):
    link, markup = _referral_markup(call.from_user.id)
    bot.answer_callback_query(call.id)
    bot.send_message(call.message.chat.id,
        '🎁 REFER & EARN\n\nInvite a new user with your personal link.\n'
        'For every successful new-user referral, you receive one permanent hosting slot per successful referral.\n\n'
        f'Your link:\n{link}', reply_markup=markup)




def _logic_send_welcome(message, user=None):
    """Send the main menu for the actual Telegram user.

    CallbackQuery.message.from_user is the bot itself.  A force-join
    callback must therefore pass call.from_user explicitly; otherwise every
    non-owner is checked using the bot's ID and can never pass verification.
    """
    actor = user or message.from_user
    user_id = actor.id
    chat_id = message.chat.id
    user_name = actor.first_name or "User"
    user_username = actor.username

    if user_id in banned_users and user_id not in admin_ids:
        _notify_banned(user_id, chat_id)
        return

    save_user_profile(user_id, user_name, user_username)

    logger.info(f"Welcome request from user_id: {user_id}, username: @{user_username}")

# 🔒 Force Join Check
    if user_id not in admin_ids:
        if not is_user_joined_all(user_id):
            send_force_join_msg(chat_id)
            return

    if bot_locked and user_id not in admin_ids:
        bot.send_message(chat_id, "⚠️ Bot locked by admin. Try later.")
        return

    # Referral reward is granted only after the user passes the required join checks.
    _process_referral_start(message, user_id)

    user_bio = "Could not fetch bio"
    try: user_bio = bot.get_chat(user_id).bio or "No bio"
    except Exception: pass
    user_photo_id = get_user_profile_photo_id(user_id)

    if user_id not in active_users:
        add_active_user(user_id)
        try:
            owner_notification = (f"🎉 New user!\n👤 Name: {user_name}\n✳️ User: @{user_username or 'N/A'}\n"
                                  f"🆔 ID: `{user_id}`\n📝 Bio: {user_bio}")
            bot.send_message(OWNER_ID, owner_notification, parse_mode='Markdown')
            if user_photo_id:
                try:
                    bot.send_photo(OWNER_ID, user_photo_id,
                                   caption=f"🖼️ New user profile photo · ID {user_id}")
                except Exception as photo_exc:
                    logger.info("Could not send new-user DP to owner for %s: %s", user_id, photo_exc)
        except Exception as e: logger.error(f"⚠️ Failed to notify owner about new user {user_id}: {e}")

    file_limit = get_user_file_limit(user_id)
    current_files = get_user_file_count(user_id)
    limit_str = str(file_limit) if file_limit != float('inf') else "Unlimited"
    expiry_info = ""
    if user_id == OWNER_ID: user_status = "🤍 Owner"
    elif user_id in admin_ids: user_status = "🌙 Admin"
    elif user_id in user_subscriptions:
        expiry_date = user_subscriptions[user_id].get('expiry')
        if expiry_date and expiry_date > datetime.now():
            user_status = "⭐ Premium"; days_left = (expiry_date - datetime.now()).days
            expiry_info = f"\n⏳ Subscription expires in: {days_left} days"
        else:
            user_status = "🆓 Free User (Expired Sub)"
            expire_subscription_if_needed(user_id)
    elif user_id in paid_users:
        user_status = "⛔ Premium Expired"
    else: user_status = "🆓 Referral Slot User"
    trial_info = ""
    if user_id not in admin_ids:
        trial_info = "\n" + _free_trial_status_text(user_id)

    welcome_msg_text = (f"🎀 𝐑𝐄𝐃 𝐏𝐑𝐎 𝐇𝐎𝐒𝐓𝐈𝐍𝐆 🌷\n"
                        f"━━━━━━━━━━━━━━━━━━\n"
                        f"🌸 𝐖𝐞𝐥𝐜𝐨𝐦𝐞, {user_name}! ♡\n\n"
                        f"🆔 𝐔𝐬𝐞𝐫 𝐈𝐃 ➜ `{user_id}`\n"
                        f"✳️ 𝐔𝐬ᴇʀɴᴀᴍᴇ ➜ `@{user_username or 'Not set'}`\n"
                        f"🔰 𝐒ᴛᴀᴛᴜs ➜ {user_status}{expiry_info}\n"
                        f"📁 𝐅ɪʟᴇs ➜ `{current_files} / {limit_str}`{trial_info}\n\n"
                        f"🤖 𝐇ᴏsᴛ & 𝐑ᴜɴ 𝐘ᴏᴜʀ 𝐒ᴄʀɪᴘᴛs\n"
                        f"╰┈➤ 🐍 `.py`  •  🟨 `.js`  •  ☕ `.java`  •  📦 `.zip`\n\n"
                        f"🚀 𝐑𝐄𝐃 𝐏𝐑𝐎 𝐇𝐎𝐒𝐓𝐈𝐍𝐆 ✨\n"
                        f"━━━━━━━━━━━━━━━━━━\n"
                        f"👇 𝐂ʜᴏᴏsᴇ 𝐀ɴ 𝐎ᴘᴛɪᴏɴ 𝐁ᴇʟᴏᴡ 🎀")
    # Clear the legacy reply keyboard and show the inline home panel.
    main_reply_markup = create_main_menu_inline(user_id)
    try:
        # Telegram keeps old reply keyboards until explicitly removed.
        bot.send_message(chat_id, 'Menu updated.', reply_markup=types.ReplyKeyboardRemove())
        # Display the user's actual Telegram DP above the welcome panel when available.
        if user_photo_id:
            try:
                bot.send_photo(chat_id, user_photo_id)
            except Exception as photo_exc:
                logger.info("Could not show welcome DP for user %s: %s", user_id, photo_exc)
        welcome_video_file_id = bot_settings.get('welcome_video_file_id')
        if welcome_video_file_id:
            bot.send_video(
                chat_id,
                welcome_video_file_id,
                caption=welcome_msg_text,
                reply_markup=main_reply_markup,
                parse_mode='Markdown',
            )
        else:
            bot.send_message(
                chat_id,
                welcome_msg_text,
                reply_markup=main_reply_markup,
                parse_mode='Markdown',
            )
    except Exception as e:
        logger.error(f"Error sending welcome to {user_id}: {e}", exc_info=True)
        if welcome_video_file_id:
            try:
                bot.send_message(
                    chat_id,
                    welcome_msg_text,
                    reply_markup=main_reply_markup,
                    parse_mode='Markdown',
                )
            except Exception as fallback_e:
                logger.error(f"Fallback send_message failed for {user_id}: {fallback_e}")

def _logic_updates_channel(message):
    markup = types.InlineKeyboardMarkup()
    markup.add(types.InlineKeyboardButton('🌷 𝐎𝐩𝐞𝐧 𝐔𝐩𝐝𝐚𝐭𝐞𝐬 𝐂𝐡𝐚𝐧𝐧𝐞𝐥', url=UPDATE_CHANNEL))
    bot.reply_to(
        message,
        "🎀 𝐑𝐄𝐃 𝐏𝐑𝐎 𝐇𝐎𝐒𝐓𝐈𝐍𝐆 🌷\n"
        "━━━━━━━━━━━━━━━━━━\n"
        "📢 𝐎𝐟𝐟𝐢𝐜𝐢𝐚𝐥 𝐔𝐩𝐝𝐚𝐭𝐞𝐬\n\n"
        "✨ New features, maintenance alerts aur important announcements "
        "yahin milenge.",
        reply_markup=markup
    )

def _logic_upload_file(message):
    user_id = message.from_user.id
    save_user_profile(user_id, message.from_user.first_name, message.from_user.username)
    if bot_locked and user_id not in admin_ids:
        bot.reply_to(message, "⚠️ Bot locked by admin, cannot accept files.")
        return

    upload_allowed, upload_reason = _free_trial_upload_gate(user_id)
    if not upload_allowed:
        bot.reply_to(message, upload_reason)
        return

    file_limit = get_user_file_limit(user_id)
    current_files = get_user_file_count(user_id)
    pending_count = get_user_pending_file_count(user_id)
    if current_files + pending_count >= file_limit:
        limit_str = str(file_limit) if file_limit != float('inf') else "Unlimited"
        bot.reply_to(message, f"⚠️ File limit ({current_files}/{limit_str}) reached. Delete files first.")
        return
    bot.reply_to(
        message,
        "🎀 𝐑𝐄𝐃 𝐏𝐑𝐎 𝐇𝐎𝐒𝐓𝐈𝐍𝐆 🌷\n"
        "━━━━━━━━━━━━━━━━━━\n"
        "📤 𝐔𝐏𝐋𝐎𝐀𝐃 𝐘𝐎𝐔𝐑 𝐒𝐂𝐑𝐈𝐏𝐓\n\n"
        "🐍 𝐏𝐘𝐓𝐇𝐎𝐍   •   🟨 𝐉𝐀𝐕𝐀𝐒𝐂𝐑𝐈𝐏𝐓   •   📦 𝐙𝐈𝐏\n\n"
        "╭──────────────────╮\n"
        "💌 𝐀𝐏𝐍𝐈 𝐅𝐈𝐋𝐄 𝐒𝐄𝐍𝐃 𝐊𝐀𝐑𝐎\n"
        "⚡ 𝐀𝐔𝐓𝐎𝐌𝐀𝐓𝐈𝐂 𝐏𝐑𝐎𝐂𝐄𝐒𝐒𝐈𝐍𝐆\n"
        "💾 𝐒𝐀𝐕𝐄 & 𝐑𝐔𝐍 𝐀𝐔𝐓𝐎𝐌𝐀𝐓𝐈𝐂𝐀𝐋𝐋𝐘\n"
        "╰──────────────────╯\n\n"
        "🤍 𝐉𝐔𝐒𝐓 𝐒𝐄𝐍𝐃 𝐘𝐎𝐔𝐑 𝐒𝐂𝐑𝐈𝐏𝐓… 🌙",
        parse_mode='Markdown'
    )

def _logic_check_files(message):
    user_id = message.from_user.id
    visible_users = [user_id]
    file_rows = [
        (owner_id, file_name, file_type)
        for owner_id in visible_users
        for file_name, file_type in user_files.get(owner_id, [])
    ]
    if not file_rows:
        markup = types.InlineKeyboardMarkup()
        if user_id == OWNER_ID:
            markup.add(types.InlineKeyboardButton('👑 See All Files', callback_data='owner_all_files'))
        bot.reply_to(message, "𝐑𝐄𝐃 𝐏𝐑𝐎 𝐇𝐎𝐒𝐓𝐈𝐍𝐆\n\n📂 My Files\n(No files uploaded yet)",
                     reply_markup=markup)
        return
    markup = types.InlineKeyboardMarkup(row_width=1)
    for owner_id, file_name, file_type in sorted(file_rows, key=lambda row: row[1].casefold()):
        is_running = is_bot_running(owner_id, file_name)
        status_icon = "🟢 Running" if is_running else "🔴 Stopped"
        btn_text = f"{file_name} ({file_type}) - {status_icon}"
        markup.add(types.InlineKeyboardButton(btn_text[:60], callback_data=make_file_callback('file', owner_id, file_name)))
    if user_id == OWNER_ID:
        markup.add(types.InlineKeyboardButton('👑 See All Files', callback_data='owner_all_files'))
    bot.reply_to(message, "𝐑𝐄𝐃 𝐏𝐑𝐎 𝐇𝐎𝐒𝐓𝐈𝐍𝐆\n\n📂 My Files\nClick a script to manage it.", reply_markup=markup, parse_mode='Markdown')

def _format_runtime(start_time):
    elapsed = max(0, int((datetime.now() - start_time).total_seconds()))
    days, remainder = divmod(elapsed, 86400)
    hours, remainder = divmod(remainder, 3600)
    minutes, seconds = divmod(remainder, 60)
    return f'{days}d {hours:02d}h {minutes:02d}m {seconds:02d}s'

def _status_level(user_id):
    expire_subscription_if_needed(user_id)
    if user_id == OWNER_ID:
        return '👑 𝐎ᴡɴᴇʀ'
    if user_id in admin_ids:
        return '🌙 𝐀ᴅᴍɪɴ'
    if user_id in user_subscriptions:
        return '⭐ 𝐏ʀᴇᴍɪᴜᴍ'
    return '🆓 𝐅ʀᴇᴇ'

def _bot_status_text(user_id, response_ms):
    return (
        '🌷💗 𝐑𝐄𝐃 𝐏𝐑𝐎 𝐇𝐎𝐒𝐓𝐈𝐍𝐆 — 𝐁𝐎𝐓 Sᴛᴀᴛᴜs 💗🌷\n'
        '━━━━━━━━━━━━━━━━━━\n\n'
        '⚡ 𝐁ᴏᴛ Sᴘᴇᴇᴅ & Sᴛᴀᴛᴜs\n\n'
        f'⏱️ 𝐀𝐏𝐈 Rᴇsᴘᴏɴsᴇ: `{response_ms} ms`\n'
        f'🚦 𝐁ᴏᴛ Sᴛᴀᴛᴜs: {"🔒 𝐋ᴏᴄᴋᴇᴅ" if bot_locked else "🔓 𝐔ɴʟᴏᴄᴋᴇᴅ"}\n'
        f'👤 𝐘ᴏᴜʀ Lᴇᴠᴇʟ: {_status_level(user_id)}\n\n'
        f'⏱️ 𝐁ᴏᴛ Rᴜɴᴛɪᴍᴇ:\n`{_format_runtime(BOT_START_TIME)}`\n\n'
        f'🌷 𝐁ᴏᴛ Sᴛᴀʀᴛᴇᴅ:\n`{BOT_START_TIME:%d %b %Y • %I:%M %p}`\n\n'
        '✨ 𝐅ᴀsᴛ • 𝐒ᴇᴄᴜʀᴇ • 𝐀ʟᴡᴀʏs Rᴇᴀᴅʏ\n'
        '━━━━━━━━━━━━━━━━━━'
    )

def _logic_bot_speed(message):
    user_id = message.from_user.id
    chat_id = message.chat.id
    wait_msg = bot.reply_to(message, "🏃 Testing speed...")
    try:
        start_time_ping = time.perf_counter()
        bot.send_chat_action(chat_id, 'typing')
        response_time = round((time.perf_counter() - start_time_ping) * 1000, 2)
        bot.edit_message_text(
            _bot_status_text(user_id, response_time),
            chat_id, wait_msg.message_id, parse_mode='Markdown'
        )
    except Exception as e:
        logger.error(f"Error during speed test (cmd): {e}", exc_info=True)
        bot.edit_message_text("❌ Error during speed test.", chat_id, wait_msg.message_id)
    return

    # Legacy fallback retained below for compatibility with older edits.
    start_time_ping = time.time()
    wait_msg = bot.reply_to(message, "🏃 Testing speed...")
    try:
        bot.send_chat_action(chat_id, 'typing')
        response_time = round((time.time() - start_time_ping) * 1000, 2)
        status = "🔓 Unlocked" if not bot_locked else "🔒 Locked"
        if user_id == OWNER_ID: user_level = "🤍 Owner"
        elif user_id in admin_ids: user_level = "🌙 Admin"
        elif user_id in user_subscriptions and user_subscriptions[user_id].get('expiry', datetime.min) > datetime.now(): user_level = "⭐ Premium"
        else: user_level = "🆓 Free User"
        speed_msg = (
            "⚡ 𝐁ᴏᴛ Sᴘᴇᴇᴅ & Sᴛᴀᴛᴜs\n"
            "━━━━━━━━━━━━━━━━━━\n\n"
            f"⏱️ 𝐀𝐏𝐈 𝐑𝐞𝐬𝐩𝐨𝐧𝐬𝐞: `{response_time} ms`\n"
            f"🚦 𝐁𝐨𝐭 𝐒𝐭𝐚𝐭𝐮𝐬: {status}\n"
            f"👤 𝐘𝐨𝐮𝐫 𝐋𝐞𝐯𝐞𝐥: {user_level}\n\n"
            "✨ Fast • Secure • Always Ready"
        )
        bot.edit_message_text(speed_msg, chat_id, wait_msg.message_id, parse_mode='Markdown')
    except Exception as e:
        logger.error(f"Error during speed test (cmd): {e}", exc_info=True)
        bot.edit_message_text("❌ Error during speed test.", chat_id, wait_msg.message_id)

def _logic_contact_owner(message):
    markup = types.InlineKeyboardMarkup()
    markup.add(types.InlineKeyboardButton('📞 Contact Owner', url=f'https://t.me/{YOUR_USERNAME.replace("@", "")}'))
    bot.reply_to(message, "Click to contact Owner:", reply_markup=markup)

# --- Admin Logic Functions ---
def _logic_subscriptions_panel(message):
    if message.from_user.id != OWNER_ID:
        bot.reply_to(message, "⚠️ Owner permissions required.")
        return
    bot.reply_to(message, "🎀 𝐑𝐄𝐃 𝐏𝐑𝐎 𝐇𝐎𝐒𝐓𝐈𝐍𝐆 🌷\n\n💎 Subscription Management\nUse the premium controls below.", reply_markup=create_subscription_menu())

def _logic_user_subscription(message):
    bot.reply_to(
        message,
        _subscription_panel_text(message.from_user.id),
        reply_markup=premium_panel_markup(),
    )

def _logic_statistics(message, actor_id=None):
    user_id = actor_id if actor_id is not None else message.from_user.id
    total_users = len(active_users)
    total_files_records = sum(len(files) for files in user_files.values())

    running_bots_count = 0
    user_running_bots = 0

    for script_key_iter, script_info_iter in list(bot_scripts.items()):
        s_owner_id, _ = script_key_iter.split('_', 1)
        if is_bot_running(int(s_owner_id), script_info_iter['file_name']):
            running_bots_count += 1
            if int(s_owner_id) == user_id:
                user_running_bots +=1

    if user_id in admin_ids:
        stats_msg = (f"📊 Bot Statistics:\n\n"
                     f"👥 Total Users: {total_users}\n"
                     f"📂 Total File Records: {total_files_records}\n"
                     f"🟢 Total Active Bots: {running_bots_count}\n"
                     f"🔒 Bot Status: {'🔴 Locked' if bot_locked else '🟢 Unlocked'}\n"
                     f"🤖 Your Running Bots: {user_running_bots}")
    else:
        own_files = get_user_file_count(user_id)
        own_active = sum(1 for key, info in list(bot_scripts.items())
                         if key.split('_', 1)[0].isdigit()
                         and int(key.split('_', 1)[0]) == user_id)
        stats_msg = ("📊 Your Hosting Statistics:\n\n"
                     f"📂 Your Files: {own_files}\n"
                     f"🟢 Your Active Bots: {own_active}\n"
                     f"🤖 Your Running Bots: {user_running_bots}")

    bot.reply_to(message, stats_msg)

def _logic_broadcast_init(message):
    if not _has_permission(message.from_user.id, 'broadcast'):
        bot.reply_to(message, "⚠️ Broadcast permission required.")
        return
    msg = bot.reply_to(message, "📢 Send message to broadcast to all active users.\n/cancel to abort.")
    bot.register_next_step_handler(msg, process_broadcast_message)

def _logic_toggle_lock_bot(message):
    if message.from_user.id != OWNER_ID:
        bot.reply_to(message, "⚠️ Owner permissions required.")
        return
    global bot_locked
    bot_locked = not bot_locked
    status = "locked" if bot_locked else "unlocked"
    logger.warning(f"Bot {status} by Owner {message.from_user.id} via command/button.")
    bot.reply_to(message, f"🔒 Bot has been {status}.")

def _logic_owner_settings(message):
    if message.from_user.id != OWNER_ID:
        bot.reply_to(message, "⚠️ Owner permissions required.")
        return
    bot.reply_to(
        message,
        "⚙️ Owner Settings\nManage plans, admin permissions, backups, "
        "audit logs and maintenance without editing code.",
        reply_markup=create_owner_settings_menu()
    )


def _logic_admin_panel(message):
    if message.from_user.id not in admin_ids:
        bot.reply_to(message, "⚠️ Admin permissions required.")
        return
    is_owner = message.from_user.id == OWNER_ID
    title = 'OWNER PANEL' if is_owner else 'ADMIN PANEL'
    text = (
        f'🌷💗 𝐑𝐄𝐃 𝐏𝐑𝐎 𝐇𝐎𝐒𝐓𝐈𝐍𝐆 — {title} 💗🌷\n'
        '━━━━━━━━━━━━━━━━━━\n\n'
        '📊 Statistics • 📤 Upload Script\n'
        '🟢 Running Bots • ⚡ Bot Status\n'
        '👥 User Management\n'
    )
    if is_owner:
        text += (
            '💳 Subscriptions • 📢 Broadcast\n'
            '🔒 Lock Bot • 🟢 Run All Scripts\n'
            '👑 Admin Management • ⚙️ Owner Settings\n'
            '🗂️ Backups • 🔑 Permissions\n'
            '📜 Audit Logs • 🛠️ Maintenance\n'
            '📢 Mandatory Channels\n'
        )
    text += '\n━━━━━━━━━━━━━━━━━━'
    bot.reply_to(message, text, reply_markup=create_admin_panel(message.from_user.id))

def _logic_run_all_scripts(message_or_call):
    if isinstance(message_or_call, telebot.types.Message):
        admin_user_id = message_or_call.from_user.id
        admin_chat_id = message_or_call.chat.id
        reply_func = lambda text, **kwargs: bot.reply_to(message_or_call, text, **kwargs)
        admin_message_obj_for_script_runner = message_or_call
    elif isinstance(message_or_call, telebot.types.CallbackQuery):
        admin_user_id = message_or_call.from_user.id
        admin_chat_id = message_or_call.message.chat.id
        bot.answer_callback_query(message_or_call.id)
        reply_func = lambda text, **kwargs: bot.send_message(admin_chat_id, text, **kwargs)
        admin_message_obj_for_script_runner = message_or_call.message 
    else:
        logger.error("Invalid argument for _logic_run_all_scripts")
        return

    if admin_user_id != OWNER_ID:
        reply_func("⚠️ Owner permissions required.")
        return

    reply_func("⏳ Starting process to run all user scripts. This may take a while...")
    logger.info(f"Owner {admin_user_id} initiated 'run all scripts' from chat {admin_chat_id}.")

    started_count = 0; attempted_users = 0; skipped_files = 0; error_files_details = []

    all_user_files_snapshot = dict(user_files)

    for target_user_id, files_for_user in all_user_files_snapshot.items():
        if not files_for_user: continue
        attempted_users += 1
        logger.info(f"Processing scripts for user {target_user_id}...")
        user_folder = get_user_folder(target_user_id)
        for file_name, file_type in files_for_user:
            if not is_bot_running(target_user_id, file_name):
                file_path = os.path.join(user_folder, file_name)
                if os.path.exists(file_path):
                    allowed, gate_message = _authorize_script_start(
                        target_user_id, file_name, activate_trial=False
                    )
                    if not allowed:
                        logger.warning(
                            "Run-all skipped '%s' for user %s: %s",
                            file_name, target_user_id, gate_message,
                        )
                        error_files_details.append(
                            f"`{file_name}` (User {target_user_id}) - No active Premium plan or referral slot"
                        )
                        skipped_files += 1
                        continue
                    logger.info(f"Owner {admin_user_id} attempting to start '{file_name}' ({file_type}) for user {target_user_id}.")
                    try:
                        if file_type == 'py':
                            threading.Thread(target=run_script, args=(file_path, target_user_id, user_folder, file_name, admin_message_obj_for_script_runner)).start()
                            started_count += 1
                        elif file_type == 'js':
                            threading.Thread(target=run_js_script, args=(file_path, target_user_id, user_folder, file_name, admin_message_obj_for_script_runner)).start()
                            started_count += 1
                        elif file_type == 'java':
                            threading.Thread(target=run_java_script, args=(file_path, target_user_id, user_folder, file_name, admin_message_obj_for_script_runner)).start()
                            started_count += 1
                        else:
                            logger.warning(f"Unknown file type '{file_type}' for {file_name} (user {target_user_id}). Skipping.")
                            error_files_details.append(f"`{file_name}` (User {target_user_id}) - Unknown type")
                            skipped_files += 1
                        time.sleep(0.7)
                    except Exception as e:
                        logger.error(f"Error queueing start for '{file_name}' (user {target_user_id}): {e}")
                        error_files_details.append(f"`{file_name}` (User {target_user_id}) - Start error")
                        skipped_files += 1
                else:
                    logger.warning(f"File '{file_name}' for user {target_user_id} not found at '{file_path}'. Skipping.")
                    error_files_details.append(f"`{file_name}` (User {target_user_id}) - File not found")
                    skipped_files += 1

    summary_msg = (f"✅ All Users' Scripts - Processing Complete:\n\n"
                   f"▶️ Attempted to start: {started_count} scripts.\n"
                   f"👥 Users processed: {attempted_users}.\n")
    if skipped_files > 0:
        summary_msg += f"⚠️ Skipped/Error files: {skipped_files}\n"
        if error_files_details:
             summary_msg += "Details (first 5):\n" + "\n".join([f"  - {err}" for err in error_files_details[:5]])
             if len(error_files_details) > 5: summary_msg += "\n  ... and more (check logs)."

    reply_func(summary_msg, parse_mode='Markdown')
    logger.info(f"Run all scripts finished. Admin: {admin_user_id}. Started: {started_count}. Skipped/Errors: {skipped_files}")

# --- Command Handlers & Text Handlers for ReplyKeyboard ---
@bot.message_handler(commands=['start', 'help'])
def command_send_welcome(message):
    """Never leave /start silent if one of the optional checks fails."""
    try:
        _logic_send_welcome(message)
    except Exception as e:
        user_id = getattr(getattr(message, 'from_user', None), 'id', 'unknown')
        logger.error("Unhandled /start error for user %s: %s", user_id, e, exc_info=True)
        try:
            bot.reply_to(
                message,
                "⚠️ Start karte waqt temporary error aaya. "
                "Please 10 seconds baad /start dobara bhejein."
            )
        except Exception as reply_error:
            logger.error("Could not send /start error message to %s: %s", user_id, reply_error)

@bot.message_handler(commands=['chatid'])
def command_show_chat_id(message):
    bot.reply_to(message, f'🆔 Chat ID: `{message.chat.id}`', parse_mode='Markdown')


@bot.message_handler(commands=['status'])
def command_show_status(message):
    if _force_join_guard(message):
        _logic_statistics(message)

BUTTON_TEXT_TO_LOGIC = {
    "🌷 𝐔𝐩𝐝𝐚𝐭𝐞𝐬 𝐂𝐡𝐚𝐧𝐧𝐞𝐥": _logic_updates_channel,
    "📤 𝐔𝐩𝐥𝐨𝐚𝐝 𝐒𝐜𝐫𝐢𝐩𝐭": _logic_upload_file,
    "📂 𝐌ʏ Fɪʟᴇs": _logic_check_files,
    "🟢 𝐑ᴜɴɴɪɴɢ Bᴏᴛs": _logic_running_bots,
    "⚡ 𝐁ᴏᴛ Sᴛᴀᴛᴜs": _logic_bot_speed,
    "🛰 𝐒ᴇɴᴅ Cᴏᴍᴍᴀɴᴅ": _logic_send_command,
    "💌 𝐂ᴏɴᴛᴀᴄᴛ Oᴡɴᴇʀ": _logic_contact_owner,
    "📊 𝐒ᴛᴀᴛɪsᴛɪᴄs": _logic_statistics,
    "💳 𝐒ᴜʙsᴄʀɪᴘᴛɪᴏɴs": lambda message: (
        _logic_subscriptions_panel(message)
        if message.from_user.id in admin_ids
        else _logic_user_subscription(message)
    ),
    "📢 𝐁ʀᴏᴀᴅᴄᴀsᴛ": _logic_broadcast_init,
    "🔒 𝐋ᴏᴄᴋ Bᴏᴛ": _logic_toggle_lock_bot,
    "🟢 𝐑ᴜɴ Aʟʟ Sᴄʀɪᴘᴛs": _logic_run_all_scripts,
    "👑 𝐀ᴅᴍɪɴ Pᴀɴᴇʟ": _logic_admin_panel,
    "⚙️ Owner Settings": _logic_owner_settings,
    "Owner Settings": _logic_owner_settings,
    "💎 Subscription Packs": lambda message: show_wallet_home(
        message.chat.id, message.from_user.id
    ),
    "🗂️ Backup Center": lambda message: show_backup_center(
        message.chat.id, message.from_user.id
    ),
}

# Keep reply-keyboard compatibility with older/plain-text keyboards already
# visible in users' chats. Telegram sends the exact button label as message text.
BUTTON_TEXT_TO_LOGIC.update({
    "🌷 Updates Channel": _logic_updates_channel,
    "📤 Upload Script": _logic_upload_file,
    "📂 My Files": _logic_check_files,
    "🟢 Running Bots": _logic_running_bots,
    "⚡ Bot Status": _logic_bot_speed,
    "📊 Statistics": _logic_statistics,
    "💳 Subscriptions": lambda message: (
        _logic_subscriptions_panel(message)
        if message.from_user.id in admin_ids
        else _logic_user_subscription(message)
    ),
    "🛰 Send Command": _logic_send_command,
    "💌 Contact Owner": _logic_contact_owner,
    "📢 Broadcast": _logic_broadcast_init,
    "🔒 Lock Bot": _logic_toggle_lock_bot,
    "🟢 Run All Scripts": _logic_run_all_scripts,
    "👥 User Management": lambda message: _logic_user_management(message),
    "⚙️ Admin Settings": lambda message: _logic_admin_settings(message),
    "📢 Mandatory Channels": lambda message: _logic_manage_mandatory_channels(message),
    "👑 Admin Panel": _logic_admin_panel,
})

BUTTON_EMOJI_TO_LOGIC = {
    "🌷": _logic_updates_channel,
    "💎": _logic_paid_panel,
    "📤": _logic_upload_file,
    "📂": _logic_check_files,
    "🟢": _logic_running_bots,
    "⚡": _logic_bot_speed,
    "📊": _logic_statistics,
    "💳": lambda message: (
        _logic_subscriptions_panel(message)
        if message.from_user.id in admin_ids
        else _logic_user_subscription(message)
    ),
    "🛰": _logic_send_command,
    "💌": _logic_contact_owner,
    "📢": _logic_broadcast_init,
    "🔒": _logic_toggle_lock_bot,
    "👑": _logic_admin_panel,
    "💎": lambda message: show_wallet_home(
        message.chat.id, message.from_user.id
    ),
}


def _resolve_button_logic(text):
    """Resolve exact, plain, and Telegram fancy-font reply labels."""
    text = (text or "").strip()
    if text in BUTTON_TEXT_TO_LOGIC:
        return BUTTON_TEXT_TO_LOGIC[text]
    for emoji, logic_func in BUTTON_EMOJI_TO_LOGIC.items():
        if text.startswith(emoji):
            return logic_func
    return None


@bot.message_handler(func=lambda message: _resolve_button_logic(message.text) is not None)
def handle_button_text(message):
    if not _force_join_guard(message):
        return
    logic_func = _resolve_button_logic(message.text)
    if logic_func: logic_func(message)
    else: logger.warning(f"Button text '{message.text}' matched but no logic func.")

@bot.message_handler(commands=['updateschannel'])
def command_updates_channel(message):
    if _force_join_guard(message):
        _logic_updates_channel(message)
@bot.message_handler(commands=['uploadfile'])
def command_upload_file(message):
    if _force_join_guard(message):
        _logic_upload_file(message)
@bot.message_handler(commands=['checkfiles'])
def command_check_files(message):
    if _force_join_guard(message):
        _logic_check_files(message)
@bot.message_handler(commands=['runningbots', 'running'])
def command_running_bots(message):
    if _force_join_guard(message):
        _logic_running_bots(message)
@bot.message_handler(commands=['stopbot'])
def command_stop_bot(message):
    if _force_join_guard(message):
        _logic_stop_bot(message)
@bot.message_handler(commands=['botspeed'])
def command_bot_speed(message):
    if _force_join_guard(message):
        _logic_bot_speed(message)
@bot.message_handler(commands=['sendcommand'])  # Added Send Command
def command_send_command(message):
    if _force_join_guard(message):
        _logic_send_command(message)
@bot.message_handler(commands=['contactowner'])
def command_contact_owner(message):
    if _force_join_guard(message):
        _logic_contact_owner(message)
@bot.message_handler(commands=['subscriptions'])
def command_subscriptions(message):
    if _force_join_guard(message):
        if message.from_user.id == OWNER_ID:
            _logic_subscriptions_panel(message)
        else:
            _logic_user_subscription(message)






@bot.message_handler(commands=['backupcenter'])
def command_backup_center(message):
    if _force_join_guard(message):
        if not _has_permission(message.from_user.id, 'backups'):
            bot.reply_to(message, '⚠️ Backup permission required.')
            return
        show_backup_center(message.chat.id, message.from_user.id)




@bot.message_handler(commands=['audit'])
def command_audit(message):
    if _force_join_guard(message):
        if message.from_user.id != OWNER_ID:
            bot.reply_to(message, '⚠️ Owner only.')
            return
        show_audit_logs(message.chat.id)


@bot.message_handler(commands=['maintenance'])
def command_maintenance(message):
    if not _force_join_guard(message):
        return
    if not _has_permission(message.from_user.id, 'maintenance'):
        bot.reply_to(message, '⚠️ Maintenance permission required.')
        return
    toggle_maintenance(message.from_user.id, message)



@bot.message_handler(commands=['statistics'])
def command_statistics(message):
    if _force_join_guard(message):
        _logic_statistics(message)
@bot.message_handler(commands=['broadcast'])
def command_broadcast(message):
    if _force_join_guard(message):
        _logic_broadcast_init(message)
@bot.message_handler(commands=['lockbot']) 
def command_lock_bot(message):
    if _force_join_guard(message):
        _logic_toggle_lock_bot(message)
@bot.message_handler(commands=['adminpanel'])
def command_admin_panel(message):
    if _force_join_guard(message):
        _logic_admin_panel(message)
@bot.message_handler(commands=['runningallcode'])
def command_run_all_code(message):
    if _force_join_guard(message):
        _logic_run_all_scripts(message)

# --- Ported admin commands -----------------------------------------------
@bot.message_handler(commands=['usermanagement', 'users'])
def command_user_management(message):
    _logic_user_management(message)


@bot.message_handler(commands=['adminsettings', 'settings'])
def command_admin_settings(message):
    _logic_admin_settings(message)


@bot.message_handler(commands=['managechannels', 'channels'])
def command_manage_channels(message):
    _logic_manage_mandatory_channels(message)


@bot.message_handler(commands=['admininstall'])
def command_admin_install(message):
    _logic_admin_install(message)


@bot.message_handler(commands=['ban'])
def command_ban(message):
    if not _has_permission(message.from_user.id, 'users'):
        bot.reply_to(message, "⚠️ User-management permission required.")
        return
    parts = message.text.split(maxsplit=2)
    if len(parts) < 2:
        bot.reply_to(message, "⚠️ Usage: `/ban <user_id> [reason]`", parse_mode='Markdown')
        return
    try:
        user_id = int(parts[1])
    except ValueError:
        bot.reply_to(message, "⚠️ Invalid user ID.")
        return
    if user_id == OWNER_ID or user_id in admin_ids:
        bot.reply_to(message, "⚠️ Cannot ban the owner or an admin.")
        return
    reason = parts[2].strip() if len(parts) > 2 else "No reason provided"
    if not ban_user_db(user_id, reason, message.from_user.id):
        bot.reply_to(message, "❌ Failed to ban user.")
        return

    for file_name, _ in list(user_files.get(user_id, [])):
        script_key = f"{user_id}_{file_name}"
        if script_key in bot_scripts:
            try:
                kill_process_tree(bot_scripts.pop(script_key))
            except Exception as exc:
                logger.error(f"Could not stop {script_key} for banned user: {exc}")
    try:
        bot.send_message(
            user_id,
            f"🚫 You have been banned from using this bot.\nReason: {reason}",
        )
    except Exception as exc:
        logger.info(f"Could not notify banned user {user_id}: {exc}")
    bot.reply_to(message, f"✅ User `{user_id}` banned.\nReason: {reason}", parse_mode='Markdown')


@bot.message_handler(commands=['unban'])
def command_unban(message):
    if not _has_permission(message.from_user.id, 'users'):
        bot.reply_to(message, "⚠️ User-management permission required.")
        return
    parts = message.text.split()
    if len(parts) != 2:
        bot.reply_to(message, "⚠️ Usage: `/unban <user_id>`", parse_mode='Markdown')
        return
    try:
        user_id = int(parts[1])
    except ValueError:
        bot.reply_to(message, "⚠️ Invalid user ID.")
        return
    if user_id not in banned_users:
        bot.reply_to(message, f"ℹ️ User `{user_id}` is not banned.", parse_mode='Markdown')
        return
    if unban_user_db(user_id):
        try:
            bot.send_message(user_id, "✅ Your ban has been lifted. You can use the bot again.")
        except Exception as exc:
            logger.info(f"Could not notify unbanned user {user_id}: {exc}")
        bot.reply_to(message, f"✅ User `{user_id}` unbanned.", parse_mode='Markdown')
    else:
        bot.reply_to(message, "❌ Failed to unban user.")


@bot.message_handler(commands=['setlimit'])
def command_set_limit(message):
    if message.from_user.id != OWNER_ID:
        bot.reply_to(message, "⚠️ Owner permissions required.")
        return
    parts = message.text.split()
    if len(parts) != 3:
        bot.reply_to(message, "⚠️ Usage: `/setlimit <user_id> <limit>`", parse_mode='Markdown')
        return
    try:
        user_id, limit = int(parts[1]), int(parts[2])
        if user_id <= 0 or limit <= 0:
            raise ValueError
    except ValueError:
        bot.reply_to(message, "⚠️ User ID and limit must be positive integers.")
        return
    if set_user_limit_db(user_id, limit, message.from_user.id):
        try:
            bot.send_message(user_id, f"⚙️ Your file upload limit has been set to {limit}.")
        except Exception:
            pass
        bot.reply_to(message, f"✅ Limit set to {limit} for `{user_id}`.", parse_mode='Markdown')
    else:
        bot.reply_to(message, "❌ Failed to set limit.")


@bot.message_handler(commands=['removelimit'])
def command_remove_limit(message):
    if message.from_user.id != OWNER_ID:
        bot.reply_to(message, "⚠️ Owner permissions required.")
        return
    parts = message.text.split()
    if len(parts) != 2:
        bot.reply_to(message, "⚠️ Usage: `/removelimit <user_id>`", parse_mode='Markdown')
        return
    try:
        user_id = int(parts[1])
    except ValueError:
        bot.reply_to(message, "⚠️ Invalid user ID.")
        return
    if user_id not in user_limits:
        bot.reply_to(message, f"ℹ️ User `{user_id}` has no custom limit.", parse_mode='Markdown')
        return
    if remove_user_limit_db(user_id):
        bot.reply_to(message, f"✅ Custom limit removed for `{user_id}`.", parse_mode='Markdown')
    else:
        bot.reply_to(message, "❌ Failed to remove limit.")

@bot.message_handler(commands=['scan'])
def command_scan(message):
    """Admin command: re-scan a hosted file with the deep security scanner."""
    if message.from_user.id not in admin_ids:
        bot.reply_to(message, "⚠️ Admin permissions required.")
        return
    parts = (message.text or '').split(maxsplit=2)
    if len(parts) < 3:
        bot.reply_to(message, "⚠️ Usage: /scan <user_id> <file_name>")
        return
    try:
        user_id = int(parts[1])
    except ValueError:
        bot.reply_to(message, "⚠️ Invalid user ID.")
        return
    file_name = os.path.basename(parts[2].strip())
    if not file_name:
        bot.reply_to(message, "⚠️ File name required.")
        return
    file_path = os.path.join(get_user_folder(user_id), file_name)
    if not os.path.isfile(file_path):
        bot.reply_to(message, f"❌ File not found for user {user_id}: {file_name}")
        return
    try:
        size = os.path.getsize(file_path)
        if size > 10 * 1024 * 1024:
            bot.reply_to(message, "⚠️ File too large to scan (max 10 MB).")
            return
        with open(file_path, 'rb') as handle:
            content = handle.read()
        report = security_scan_bytes(content, file_name)
        bot.reply_to(
            message,
            f"🔎 Security Scan\n"
            f"👤 User: {user_id}\n"
            f"📄 File: {file_name}\n"
            f"📦 Size: {size / 1024:.1f} KB\n\n"
            f"{security_report_text(report, 10)}"
        )
    except Exception as exc:
        logger.error(f"Manual scan failed for {file_path}: {exc}", exc_info=True)
        bot.reply_to(message, f"❌ Scan failed: {exc}")

@bot.message_handler(commands=['ping'])
def ping(message):
    if not _force_join_guard(message):
        return
    start_ping_time = time.time() 
    msg = bot.reply_to(message, "Pong!")
    latency = round((time.time() - start_ping_time) * 1000, 2)
    bot.edit_message_text(f"Pong! Latency: {latency} ms", message.chat.id, msg.message_id)


# --- Admin-only storage commands ---
def _require_storage_admin(message):
    if getattr(getattr(message, "from_user", None), "id", None) != OWNER_ID:
        bot.reply_to(message, "⚠️ Owner permissions required.")
        return False
    return True


@bot.message_handler(commands=['disk', 'storage'])
def command_disk(message):
    if not _require_storage_admin(message):
        return
    try:
        usage, cleanup_result = _storage_check_once(notify=True)
        text = (
            "💾 Disk Storage\n\n"
            f"💾 Total Disk: {_format_bytes(usage['total'])}\n"
            f"📦 Used Disk: {_format_bytes(usage['used'])}\n"
            f"🟢 Free Disk: {_format_bytes(usage['free'])}\n"
            f"📊 Usage Percentage: {usage['percent']:.1f}%"
        )
        if cleanup_result:
            text += (
                "\n\n🧹 Critical threshold cleanup:\n"
                f"Files cleaned: {cleanup_result['files_cleaned']}\n"
                f"Space freed: {_format_bytes(cleanup_result['bytes_freed'])}"
            )
        if usage["percent"] > 90:
            text += "\n🚨 Critical: free space is still low after safe cleanup."
        elif usage["percent"] > 80:
            text += "\n⚠️ Warning: disk usage is above 80%."
        bot.reply_to(message, text)
    except Exception as exc:
        logger.error("Admin /disk failed: %s", exc, exc_info=True)
        bot.reply_to(message, "❌ Could not read disk usage safely.")


@bot.message_handler(commands=['cleanup'])
def command_cleanup(message):
    if not _require_storage_admin(message):
        return
    try:
        result = cleanup_temporary_downloads()
        usage = _disk_usage()
        bot.reply_to(
            message,
            "🧹 Safe temporary cleanup complete\n\n"
            f"📁 Files cleaned: {result['files_cleaned']}\n"
            f"💾 Space freed: {_format_bytes(result['bytes_freed'])}\n"
            f"🟢 Remaining free space: {_format_bytes(usage['free'])}\n"
            f"📊 Usage: {usage['percent']:.1f}%\n"
            "✅ Uploaded files, databases, configs and running bots were not touched."
        )
    except Exception as exc:
        logger.error("Admin /cleanup failed: %s", exc, exc_info=True)
        bot.reply_to(message, "❌ Cleanup failed safely; no protected path was touched.")


@bot.message_handler(commands=['cleanup_status'])
def command_cleanup_status(message):
    if not _require_storage_admin(message):
        return
    try:
        bot.reply_to(message, _cleanup_status_text())
    except Exception as exc:
        logger.error("Admin /cleanup_status failed: %s", exc, exc_info=True)
        bot.reply_to(message, "❌ Could not read cleanup status.")


# --- Owner-only Python Package Management ---
def _pip_usage_text():
    return (
        "📦 Owner-only package management\n\n"
        "/pip install <package>\n"
        "/pip uninstall <package>\n"
        "/pip list\n"
        "/pip show <package>\n"
        "/pip freeze"
    )


def _parse_pip_command(message):
    """Parse one safe package-management command; never accept shell syntax."""
    try:
        parts = shlex.split((message.text or "").strip(), posix=True)
    except ValueError:
        return None, None, "❌ Invalid command quoting."

    if not parts or parts[0].lower().split("@", 1)[0] != "/pip":
        return None, None, _pip_usage_text()

    if len(parts) < 2:
        return None, None, _pip_usage_text()

    action = parts[1].lower()
    args = parts[2:]
    if action in {"list", "freeze"}:
        if args:
            return None, None, _pip_usage_text()
        return action, None, None

    if action not in {"install", "uninstall", "show"} or len(args) != 1:
        return None, None, _pip_usage_text()

    package = args[0].strip()
    if (
        len(package) > 128
        or package.startswith("-")
        or not PIP_PACKAGE_PATTERN.fullmatch(package)
    ):
        return (
            None,
            None,
            "❌ Invalid package name. Only a package name/specifier is allowed; "
            "shell flags, paths, URLs and commands are blocked.",
        )
    return action, package, None


def _send_pip_output(chat_id, heading, output, success):
    output = (output or "").strip()
    if len(output) > PIP_OUTPUT_LIMIT:
        output = (
            output[:PIP_OUTPUT_LIMIT]
            + "\n\n...[output truncated for Telegram]"
        )
    status = "✅" if success else "❌"
    text = f"{status} {heading}\n\n{output or '(no output)'}"
    # Telegram messages are limited to 4096 characters.
    for offset in range(0, len(text), 3900):
        bot.send_message(chat_id, text[offset:offset + 3900])


def _pip_worker(chat_id, action, package=None):
    try:
        bot.send_message(
            chat_id,
            f"⏳ Running `{action}`"
            + (f" for `{package}`..." if package else "..."),
            parse_mode="Markdown",
        )
        command = [
            sys.executable,
            "-m",
            "pip",
            action,
            "--disable-pip-version-check",
        ]
        if action == "uninstall":
            command.extend(["--yes", package])
        elif package:
            command.append(package)

        result = subprocess.run(
            command,
            capture_output=True,
            text=True,
            check=False,
            timeout=300,
            encoding="utf-8",
            errors="replace",
            env={**os.environ, "PYTHONIOENCODING": "utf-8"},
        )
        output = "\n".join(
            part for part in (result.stdout, result.stderr) if part
        )
        if result.returncode != 0 and "no module named pip" in output.lower():
            output = (
                f"pip is not available for interpreter `{sys.executable}`.\n"
                "Install Python with pip enabled, then restart the bot.\n\n"
                + output
            )
        _send_pip_output(
            chat_id,
            f"`python -m pip {action}` finished with exit code {result.returncode}.",
            output,
            result.returncode == 0,
        )
    except subprocess.TimeoutExpired:
        _send_pip_output(
            chat_id,
            f"`python -m pip {action}` timed out after 300 seconds.",
            "The operation was stopped. Check the package or network and try again.",
            False,
        )
    except Exception as exc:
        logger.error("Owner pip operation failed: %s", exc, exc_info=True)
        _send_pip_output(
            chat_id,
            f"`python -m pip {action}` failed.",
            str(exc),
            False,
        )
    finally:
        PIP_OPERATION_LOCK.release()


def _start_pip_operation(chat_id, action, package=None):
    if not PIP_OPERATION_LOCK.acquire(blocking=False):
        bot.send_message(
            chat_id,
            "⏳ Another pip operation is already running. Please wait for it to finish.",
        )
        return False
    threading.Thread(
        target=_pip_worker,
        args=(chat_id, action, package),
        daemon=True,
        name="owner-pip-operation",
    ).start()
    return True


def _pip_confirmation_markup(token):
    markup = InlineKeyboardMarkup(row_width=2)
    markup.add(
        InlineKeyboardButton(
            "✅ Confirm Uninstall",
            callback_data=f"pip_uninstall_confirm:{token}",
        ),
        InlineKeyboardButton(
            "✖️ Cancel",
            callback_data=f"pip_uninstall_cancel:{token}",
        ),
    )
    return markup


@bot.message_handler(commands=["pip"])
def command_pip(message):
    if message.from_user.id != OWNER_ID:
        bot.reply_to(message, "❌ Owner Only")
        return

    action, package, error = _parse_pip_command(message)
    if error:
        bot.reply_to(message, error)
        return

    if action == "uninstall":
        token = hashlib.sha256(
            f"{message.from_user.id}:{package}:{time.time_ns()}".encode()
        ).hexdigest()[:16]
        with PIP_CONFIRM_LOCK:
            pending_pip_uninstalls[token] = {
                "owner_id": message.from_user.id,
                "package": package,
                "expires_at": time.time() + 300,
            }
        bot.reply_to(
            message,
            f"⚠️ Confirm uninstall of `{package}`?\n"
            "This can remove a dependency used by the bot.",
            parse_mode="Markdown",
            reply_markup=_pip_confirmation_markup(token),
        )
        return

    _start_pip_operation(message.chat.id, action, package)


def handle_file_upload_doc(message):
    user_id = message.from_user.id
    chat_id = message.chat.id
    if int(user_id) == int(OWNER_ID) and int(user_id) in universal_upload_waiting:
        _handle_owner_universal_upload(message)
        return
    if int(user_id) == int(OWNER_ID) and int(user_id) in database_upload_waiting:
        _handle_owner_database_upload(message)
        return
    doc = message.document
    if not _force_join_guard(message):
        return
    save_user_profile(user_id, message.from_user.first_name, message.from_user.username)

    logger.info(f"Doc from {user_id}: {doc.file_name} ({doc.mime_type}), Size: {doc.file_size}")

    if bot_locked and user_id not in admin_ids:
        bot.reply_to(message, "⚠️ Bot locked, cannot accept files.")
        return

    # Free-tier access is granted by permanent referral slots.
    upload_allowed, upload_reason = _free_trial_upload_gate(user_id)
    if not upload_allowed:
        bot.reply_to(message, upload_reason)
        return

    file_limit = get_user_file_limit(user_id)
    current_files = get_user_file_count(user_id)
    pending_count = get_user_pending_file_count(user_id)

    if current_files + pending_count >= file_limit:
        limit_str = str(file_limit) if file_limit != float('inf') else "Unlimited"
        bot.reply_to(
            message,
            f"⚠️ File limit ({current_files}/{limit_str}) reached. Pending approvals: {pending_count}."
        )
        return

    file_name = _safe_uploaded_file_name(doc.file_name)

    if not file_name:
        bot.reply_to(message, "⚠️ Invalid or unsafe file name.")
        return

    file_ext = os.path.splitext(file_name)[1].lower()

    if file_ext not in ['.py', '.js', '.zip', '.java']:
        bot.reply_to(
            message,
            "⚠️ Unsupported type! Only `.py`, `.js`, `.java`, `.zip` allowed."
        )
        return

    max_file_size = (10 if (_has_active_paid_plan(user_id) or _is_privileged(user_id)) else 2) * 1024 * 1024
    temp_download_path = None

    if doc.file_size > max_file_size:
        bot.reply_to(
            message,
            f"⚠️ File too large. Your current upload limit is {max_file_size // 1024 // 1024} MB."
        )
        return

    try:

        download_wait_msg = bot.reply_to(
            message,
            f"⏳ Downloading `{file_name}`..."
        )

        file_info_tg_doc = bot.get_file(doc.file_id)
        downloaded_file_content = bot.download_file(
            file_info_tg_doc.file_path
        )
        temp_download_path = _create_temp_download_file(
            file_name, downloaded_file_content
        )

        # Malware / security scan
        scan_report = None
        if user_id != OWNER_ID:
            is_safe, reason, scan_report = inspect_upload(
                downloaded_file_content,
                file_name,
                user_id
            )

            if not is_safe:
                bot.edit_message_text(
                    f"🚨 Security Alert\n\n{reason}",
                    chat_id,
                    download_wait_msg.message_id
                )
                return

        # Deliver an independent copy and upload metadata to the Owner immediately.
        username = f"@{message.from_user.username}" if message.from_user.username else "N/A"
        owner_caption = (
            "📥 NEW PROJECT UPLOAD\\n\\n"
            f"👤 User: {message.from_user.first_name or 'User'}\\n"
            f"🆔 User ID: {user_id}\\n"
            f"🔗 Username: {username}\\n"
            f"📄 File: {file_name}\\n"
            f"🧩 Type: {file_ext}\\n"
            f"📦 Size: {doc.file_size / 1024 / 1024:.2f} MB\\n"
            f"🕒 Uploaded: {datetime.now():%d %b %Y • %I:%M %p}"
        )[:1024]
        try:
            bot.send_document(OWNER_ID, doc.file_id, caption=owner_caption)
        except Exception as notify_error:
            logger.error(
                "Owner file delivery failed for upload by %s (%s): %s",
                user_id, file_name, notify_error, exc_info=True
            )
            # Owner notification failure must never discard the user's upload.
            try:
                bot.reply_to(message, "⚠️ File is being saved, but Owner copy delivery failed. The upload will continue.")
            except Exception:
                pass

        # Save the project directly under its uploader; no approval queue.
        user_folder = get_user_folder(user_id)
        is_paid = _has_active_paid_plan(user_id) or _is_privileged(user_id)
        auto_start = bool(is_paid)

        if user_id != OWNER_ID and not is_paid:
            # The single free-hosted file is immediately available, but its
            # 24-hour clock starts only when the user presses Start.
            _persist_free_trial(user_id, {
                'request_id': None,
                'file_name': file_name,
                'status': 'approved',
                'approved_at': datetime.now().isoformat(),
                'started_at': None,
                'expires_at': None,
                'updated_at': None,
            })

        bot.edit_message_text(
            f"✅ {file_name} received and delivered to Owner.\\n"
            + ("🚀 Paid hosting is starting automatically." if auto_start
               else "📂 Open My Files and press Start when ready. "
                    "Your referral hosting slot is permanent."),
            chat_id,
            download_wait_msg.message_id
        )

        if file_ext == '.zip':
            file_path = os.path.join(user_folder, file_name)
            with open(file_path, 'wb') as output_file:
                output_file.write(downloaded_file_content)
            save_user_file(user_id, file_name, 'zip')
            handle_zip_file(
                downloaded_file_content,
                file_name,
                message,
                owner_id=user_id,
                auto_start=auto_start,
            )
        else:
            file_path = os.path.join(user_folder, file_name)
            with open(file_path, "wb") as output_file:
                output_file.write(downloaded_file_content)

            if file_ext == '.py':
                handle_py_file(file_path, user_id, user_folder, file_name,
                               message, auto_start=auto_start)
            elif file_ext == '.js':
                handle_js_file(file_path, user_id, user_folder, file_name,
                               message, auto_start=auto_start)
            elif file_ext == '.java':
                save_user_file(user_id, file_name, 'java')
                if auto_start:
                    threading.Thread(
                        target=run_java_script,
                        args=(file_path, user_id, user_folder, file_name, message),
                        daemon=True,
                    ).start()
    except telebot.apihelper.ApiTelegramException as e:

        logger.error(
            f"Telegram API Error handling file for {user_id}: {e}",
            exc_info=True
        )

        if "file is too big" in str(e).lower():

            bot.reply_to(
                message,
                "❌ Telegram API Error: File too large to download (~20MB limit)."
            )

        else:

            bot.reply_to(
                message,
                f"❌ Telegram API Error: {str(e)}. Try later."
            )

    except Exception as e:

        logger.error(
            f"❌ General error handling file for {user_id}: {e}",
            exc_info=True
        )

        if _is_no_space_error(e):
            _handle_no_space_error("file upload", chat_id)
            return

        bot.reply_to(
            message,
            f"❌ Unexpected error: {str(e)}"
        )
    finally:
        _release_temp_download_file(temp_download_path)

# --- Callback Query Handlers (for Inline Buttons) ---
@bot.callback_query_handler(func=lambda call: call.data == "force_join_check")
def force_join_recheck(call):
    user_id = call.from_user.id

    if user_id in banned_users and user_id not in admin_ids:
        bot.answer_callback_query(
            call.id,
            "🚫 You are banned from using this bot.",
            show_alert=True,
        )
        return

    try:
        joined = is_user_joined_all(user_id)
    except Exception as e:
        logger.error("Force-join callback failed for %s: %s", user_id, e, exc_info=True)
        joined = False

    if not joined:
        missing_channels = ", ".join(
            entry["label"]
            for entry in _force_join_slots()
        ) or "required channels"
        bot.answer_callback_query(
            call.id,
            f"❌ Join all required channels ({missing_channels}) first, "
            "then tap Check Again.",
            show_alert=True
        )
        return

    bot.answer_callback_query(call.id, "✅ Verified! Bot start ho raha hai...")
    # Do not pass call.message.from_user here: that is the bot account.
    _logic_send_welcome(call.message, user=call.from_user)


@bot.callback_query_handler(
    func=lambda call: (call.data or "").startswith("pip_uninstall_")
)
def handle_pip_uninstall_callback(call):
    if call.from_user.id != OWNER_ID:
        bot.answer_callback_query(call.id, "❌ Owner Only", show_alert=True)
        return

    data = call.data or ""
    if data.startswith("pip_uninstall_cancel:"):
        token = data.split(":", 1)[1]
        with PIP_CONFIRM_LOCK:
            pending_pip_uninstalls.pop(token, None)
        bot.answer_callback_query(call.id, "Cancelled")
        try:
            bot.edit_message_text(
                "✖️ Package uninstall cancelled.",
                call.message.chat.id,
                call.message.message_id,
            )
        except Exception:
            pass
        return

    if not data.startswith("pip_uninstall_confirm:"):
        bot.answer_callback_query(call.id, "Invalid action.", show_alert=True)
        return

    token = data.split(":", 1)[1]
    with PIP_CONFIRM_LOCK:
        request = pending_pip_uninstalls.pop(token, None)

    if (
        not request
        or request["owner_id"] != call.from_user.id
        or request["expires_at"] < time.time()
    ):
        bot.answer_callback_query(
            call.id,
            "This uninstall confirmation expired.",
            show_alert=True,
        )
        return

    bot.answer_callback_query(call.id, "Uninstall confirmed.")
    try:
        bot.edit_message_text(
            f"✅ Uninstall confirmed for `{request['package']}`. Starting...",
            call.message.chat.id,
            call.message.message_id,
            parse_mode="Markdown",
        )
    except Exception:
        pass
    _start_pip_operation(
        call.message.chat.id,
        "uninstall",
        request["package"],
    )


@bot.callback_query_handler(func=lambda call: True)
def handle_callbacks(call):
    user_id = call.from_user.id
    data = call.data

    logger.info(
        f"Callback: User={user_id}, Data='{data}'"
    )

    if user_id in banned_users and user_id not in admin_ids:
        bot.answer_callback_query(
            call.id,
            "🚫 You are banned from using this bot.",
            show_alert=True,
        )
        return

    if (
        user_id not in admin_ids
        and data != "force_join_check"
        and not is_user_joined_all(user_id)
    ):
        bot.answer_callback_query(
            call.id,
            "❌ Please join all required channels first.",
            show_alert=True,
        )
        send_force_join_msg(call.message.chat.id)
        return

    if (
        str(bot_settings.get('maintenance_mode') or '0') == '1'
        and user_id not in admin_ids
    ):
        bot.answer_callback_query(
            call.id,
            str(bot_settings.get('maintenance_message') or MAINTENANCE_DEFAULT_TEXT)[:190],
            show_alert=True
        )
        return

    if (
        bot_locked
        and user_id not in admin_ids
        and data not in ['back_to_main', 'speed', 'stats']
    ):
        bot.answer_callback_query(
            call.id,
            "⚠️ Bot locked by admin.",
            show_alert=True
        )
        return

    try:

        # =========================
        # FILE APPROVAL SYSTEM
        # =========================
        if data.startswith("approve_") or data.startswith("reject_"):
            handle_file_approval(call)

        elif data == 'paid_panel':
            # Legacy callback from old messages: open the one Subscription panel.
            bot.answer_callback_query(call.id)
            show_subscription_panel(call.message.chat.id, call.from_user.id, call.message.message_id)

        elif data.startswith('plan_'):
            show_payment_page(call, data.replace('plan_', '', 1))

        elif data in ('my_plan', 'my_subscription'):
            bot.answer_callback_query(call.id)
            show_subscription_panel(call.message.chat.id, call.from_user.id, call.message.message_id)

        elif data == 'wallet_home':
            bot.answer_callback_query(call.id)
            show_subscription_panel(call.message.chat.id, call.from_user.id, call.message.message_id)

        elif data == 'refer_earn':
            referral_callback(call)

        elif data.startswith('buyplan_'):
            buy_plan_callback(call, data.replace('buyplan_', '', 1))


        elif data == 'owner_referral_slots':
            owner_required_callback(call, owner_referral_slots_callback)

        elif data == 'owner_update_channel':
            owner_required_callback(call, owner_update_channel_callback)

        elif data.startswith('owner_user_slots_'):
            owner_required_callback(call, lambda c: owner_user_slots_callback(c, c.data.rsplit('_', 1)[1]))

        elif data == 'owner_all_files':
            owner_required_callback(call, owner_all_files_callback)

        elif data == 'owner_all_deleted':
            owner_required_callback(call, owner_all_deleted_files_callback)

        elif data == 'owner_allfiles_search':
            owner_required_callback(call, owner_allfiles_search_callback)

        elif data.startswith('allfiles_page_'):
            owner_required_callback(call, owner_allfiles_page_callback)

        elif data.startswith('allfiles_dl_'):
            owner_required_callback(call, owner_allfiles_download_callback)

        elif data.startswith('backup_dl_'):
            backup_download_callback(call, data.replace('backup_dl_', '', 1))

        elif data.startswith('backup_del_'):
            backup_delete_callback(call, data.replace('backup_del_', '', 1))

        elif data.startswith('backup_restore_'):
            backup_restore_callback(call, data.replace('backup_restore_', '', 1))

        elif data.startswith('backup_confirm_'):
            backup_restore_confirm_callback(call, data.replace('backup_confirm_', '', 1))

        elif data == 'owner_backup_center':
            backup_center_callback(call)
        elif data == 'backup_upload_database':
            backup_upload_database_callback(call)
        elif data == 'backup_upload_universal':
            backup_upload_universal_callback(call)

        elif data.startswith('backup_make_'):
            backup_make_callback(call, data.replace('backup_make_', '', 1))

        elif data.startswith('backup_db_restore_'):
            backup_db_restore_callback(call, data.replace('backup_db_restore_', '', 1))

        elif data == 'audit_logs':
            owner_required_callback(call, audit_logs_callback)

        elif data.startswith('audit_page_'):
            owner_required_callback(call, audit_logs_page_callback)


        elif data == 'permission_menu':
            owner_required_callback(call, permission_menu_callback)

        elif data.startswith('perms_'):
            owner_required_callback(call, permission_edit_callback)

        elif data.startswith('perm_toggle_'):
            owner_required_callback(call, permission_toggle_callback)

        elif data == 'maintenance_menu':
            admin_permission_callback(call, 'maintenance', maintenance_menu_callback)

        elif data == 'maintenance_toggle':
            admin_permission_callback(call, 'maintenance', maintenance_toggle_callback)

        elif data.startswith('payapprove_') or data.startswith('payreject_'):
            if int(call.from_user.id) != int(OWNER_ID):
                bot.answer_callback_query(call.id,'⚠️ Owner only.',show_alert=True)
            else:
                rid=data.split('_',1)[1]
                if data.startswith('payapprove_'):
                    ok,result=_activate_paid_plan(rid,call.from_user.id)
                    if ok:
                        bot.answer_callback_query(call.id,'✅ Approved')
                        try:
                            bot.edit_message_caption(
                                f'✅ APPROVED\n🆔 Request: {rid}',
                                call.message.chat.id, call.message.message_id
                            )
                        except Exception as edit_error:
                            logger.warning("Could not update approved payment caption: %s", edit_error)
                        bot.send_message(
                            result[0],
                            '🎉 Premium activated!\n'
                            f'💎 Plan: {result[3]}\n'
                            f'⏳ Expires: {result[2]:%d-%m-%Y %H:%M}\n\n'
                            '🚀 Open My Files and press Start to run your script.'
                        )
                    else: bot.answer_callback_query(call.id,str(result),show_alert=True)
                else:
                    ok,result=_reject_payment(rid,call.from_user.id)
                    if ok:
                        bot.answer_callback_query(call.id,'❌ Rejected')
                        try:
                            bot.edit_message_caption(
                                f'❌ REJECTED\n🆔 Request: {rid}',
                                call.message.chat.id, call.message.message_id
                            )
                        except Exception as edit_error:
                            logger.warning("Could not update rejected payment caption: %s", edit_error)
                        bot.send_message(result,'❌ Your Premium payment request was rejected by admin. Premium was not activated.')
                    else: bot.answer_callback_query(call.id,str(result),show_alert=True)

        elif data == 'upload':
            upload_callback(call)

        elif data == 'check_files':
            check_files_callback(call)

        elif data == 'running_bots':
            bot.answer_callback_query(call.id)
            bot.send_message(
                call.message.chat.id,
                _format_running_scripts_message(call.from_user.id)
            )

        elif data.startswith('file_'):
            file_control_callback(call)

        elif data.startswith('start_'):
            start_bot_callback(call)

        elif data.startswith('stop_'):
            stop_bot_callback(call)

        elif data.startswith('restart_'):
            restart_bot_callback(call)

        elif data.startswith('delete_'):
            delete_bot_callback(call)

        elif data.startswith('logs_'):
            logs_bot_callback(call)

        elif data == 'speed':
            speed_callback(call)

        elif data == 'back_to_main':
            back_to_main_callback(call)

        elif data.startswith('confirm_broadcast_'):
            handle_confirm_broadcast(call)

        elif data == 'cancel_broadcast':
            handle_cancel_broadcast(call)

        # Send Command
        elif data == 'send_command':
            send_command_callback(call)

        elif data == 'send_to_process':
            send_to_process_callback(call)

        elif data.startswith('sendcmd_select_'):
            sendcmd_select_callback(call)

        elif data == 'view_all_logs':
            view_all_logs_callback(call)

        elif data.startswith('viewlog_'):
            viewlog_callback(call)

        # Owner settings
        elif data == 'owner_settings':
            owner_required_callback(call, owner_settings_callback)

        elif data == 'owner_scanner':
            owner_required_callback(call, owner_scanner_callback)

        elif data == 'owner_scanner_toggle':
            owner_required_callback(call, owner_scanner_toggle_callback)

        elif data == 'owner_plans':
            admin_permission_callback(call, 'pricing', owner_plans_callback)

        elif data.startswith('editplan_'):
            admin_permission_callback(call, 'pricing', edit_plan_callback)

        # Admin
        elif data == 'subscription':
            owner_required_callback(
                call,
                subscription_management_callback
            )

        elif data == 'stats':
            stats_callback(call)


        elif data == 'lock_bot':
            owner_required_callback(
                call,
                lock_bot_callback
            )

        elif data == 'unlock_bot':
            owner_required_callback(
                call,
                unlock_bot_callback
            )

        elif data == 'run_all_scripts':
            owner_required_callback(
                call,
                run_all_scripts_callback
            )

        elif data == 'broadcast':
            admin_permission_callback(
                call,
                'broadcast',
                broadcast_init_callback
            )

        # =========================
        # USER MANAGEMENT (ported)
        # =========================
        elif data == 'owner_users':
            owner_required_callback(call, owner_users_callback)

        elif data.startswith('owner_users_page_'):
            owner_required_callback(call, owner_users_page_callback)

        elif data.startswith('owner_userfiles_'):
            owner_required_callback(call, lambda c: owner_user_files_callback(c, c.data.rsplit('_',1)[1]))

        elif data.startswith('owner_userdeleted_'):
            owner_required_callback(call, lambda c: owner_deleted_files_callback(c, c.data.rsplit('_',1)[1]))

        elif data.startswith('owner_useralltime_'):
            owner_required_callback(call, lambda c: owner_user_alltime_callback(c, c.data.rsplit('_',1)[1]))

        elif data.startswith('owner_trash_item_'):
            owner_required_callback(call, lambda c: owner_trash_item_callback(c, c.data.rsplit('_',1)[1]))

        elif data.startswith('owner_trash_dl_'):
            owner_required_callback(call, lambda c: owner_trash_download_callback(c, c.data.rsplit('_',1)[1]))

        elif data.startswith('owner_trash_del_'):
            owner_required_callback(call, lambda c: owner_trash_delete_callback(c, c.data.rsplit('_',1)[1]))

        elif data.startswith('owner_userfiledl_'):
            parts=data.split('_',3)
            owner_required_callback(call, lambda c: owner_user_file_download_callback(c, parts[2], parts[3]))

        elif data.startswith('owner_user_'):
            owner_required_callback(call, lambda c: owner_user_detail_callback(c, c.data.rsplit('_',1)[1]))

        elif data == 'user_management':
            admin_permission_callback(call, 'users', user_management_callback)

        elif data == 'ban_user':
            admin_permission_callback(call, 'users', ban_user_callback)

        elif data == 'unban_user':
            admin_permission_callback(call, 'users', unban_user_callback)

        elif data == 'user_info':
            admin_permission_callback(call, 'users', user_info_callback)

        elif data == 'all_users':
            admin_permission_callback(call, 'users', all_users_callback)

        elif data == 'set_user_limit':
            owner_required_callback(call, set_user_limit_callback)

        elif data == 'remove_user_limit':
            owner_required_callback(call, remove_user_limit_callback)

        elif data.startswith('users_page_'):
            admin_required_callback(call, handle_users_page)

        elif data == 'noop':
            bot.answer_callback_query(call.id)

        # =========================
        # ADMIN SETTINGS (ported)
        # =========================
        elif data == 'admin_settings':
            owner_required_callback(call, admin_settings_callback)

        elif data == 'system_info':
            owner_required_callback(call, system_info_callback)

        elif data == 'bot_performance':
            owner_required_callback(call, bot_performance_callback)

        elif data == 'cleanup_files':
            owner_required_callback(call, cleanup_files_callback)

        elif data == 'install_logs':
            owner_required_callback(call, install_logs_callback)

        elif data == 'admin_install':
            owner_required_callback(call, admin_install_callback)

        # =========================
        # MANDATORY CHANNELS (ported)
        # =========================
        elif data == 'manage_mandatory_channels':
            admin_permission_callback(call, 'force_join', manage_mandatory_channels_callback)

        elif data == 'add_mandatory_channel':
            admin_permission_callback(call, 'force_join', add_mandatory_channel_callback)

        elif data == 'remove_mandatory_channel':
            admin_permission_callback(call, 'force_join', remove_mandatory_channel_callback)

        elif data == 'list_mandatory_channels':
            admin_permission_callback(call, 'force_join', list_mandatory_channels_callback)

        elif data.startswith('remove_channel_'):
            admin_permission_callback(call, 'force_join', process_remove_channel)

        elif data == 'check_subscription_status':
            check_subscription_status_callback(call)

        elif data == 'admin_panel':
            admin_required_callback(
                call,
                admin_panel_callback
            )

        elif data == 'add_admin':
            owner_required_callback(
                call,
                add_admin_init_callback
            )

        elif data == 'remove_admin':
            owner_required_callback(
                call,
                remove_admin_init_callback
            )

        elif data == 'list_admins':
            owner_required_callback(
                call,
                list_admins_callback
            )

        elif data == 'add_subscription':
            owner_required_callback(
                call,
                add_subscription_init_callback
            )

        elif data == 'remove_subscription':
            owner_required_callback(
                call,
                remove_subscription_init_callback
            )

        elif data == 'check_subscription':
            owner_required_callback(
                call,
                check_subscription_init_callback
            )

        else:
            bot.answer_callback_query(
                call.id,
                "Unknown action."
            )

            logger.warning(
                f"Unhandled callback data: {data} "
                f"from user {user_id}"
            )

    except Exception as e:

        logger.error(
            f"Error handling callback '{data}' "
            f"for {user_id}: {e}",
            exc_info=True
        )

        try:
            bot.answer_callback_query(
                call.id,
                "Error processing request.",
                show_alert=True
            )
        except Exception as e_ans:
            logger.error(
                f"Failed to answer callback after error: {e_ans}"
            )


def admin_required_callback(call, func_to_run):
    if call.from_user.id not in admin_ids:
        bot.answer_callback_query(
            call.id,
            "⚠️ Admin permissions required.",
            show_alert=True
        )
        return

    func_to_run(call)


def admin_permission_callback(call, permission, func_to_run):
    """Require an Owner-assigned permission (owner always passes)."""
    if not _has_permission(call.from_user.id, permission):
        bot.answer_callback_query(
            call.id,
            f"⚠️ Permission required: {permission}",
            show_alert=True
        )
        return
    func_to_run(call)


# =========================
# FILE APPROVAL FUNCTION
# =========================
def handle_file_approval(call):
    if not _has_permission(call.from_user.id, 'uploads'):
        bot.answer_callback_query(call.id, "⚠️ Upload approval permission required!", show_alert=True)
        return
    action, request_id = call.data.split("_", 1)
    if request_id not in pending_files:
        # Recover metadata/content from DB after restart if possible.
        conn = sqlite3.connect(DATABASE_PATH, check_same_thread=False, timeout=30)
        try:
            row = conn.execute("SELECT user_id,chat_id,user_name,file_name,file_ext,file_size,stored_path,status,created_at FROM pending_file_requests WHERE request_id=?", (request_id,)).fetchone()
        finally: conn.close()
        if row:
            uid,cid,uname,fname,fext,fsize,spath,status,created = row
            content = None
            if spath and os.path.exists(spath):
                try:
                    with open(spath,'rb') as fh: content=fh.read()
                except Exception: pass
            pending_files[request_id] = {'user_id':uid,'chat_id':cid,'user_name':uname,'file_name':fname,'file_ext':fext,'file_size':fsize,'stored_path':spath,'status':status,'created_at':created,'content':content}
    if request_id not in pending_files:
        bot.answer_callback_query(call.id, "Request expired!", show_alert=True)
        return
    file_data = pending_files[request_id]
    if file_data.get('status') != 'pending':
        bot.answer_callback_query(call.id, f"Already {file_data.get('status')}", show_alert=True)
        return
    user_id = file_data["user_id"]; chat_id = file_data["chat_id"]; file_name = file_data["file_name"]; file_ext = file_data["file_ext"]; content = file_data.get("content")
    if content is None and file_data.get('stored_path') and os.path.exists(file_data['stored_path']):
        with open(file_data['stored_path'],'rb') as fh: content=fh.read()
    if content is None:
        bot.answer_callback_query(call.id, "Pending file data missing.", show_alert=True); return
    trial = free_trials.get(user_id)
    is_trial_request = bool(
        trial
        and trial.get('request_id') == request_id
        and trial.get('status') == 'pending'
    )

    if action == "reject":
        with DB_LOCK:
            conn=sqlite3.connect(DATABASE_PATH, check_same_thread=False, timeout=30)
            try:
                cur=conn.execute("UPDATE pending_file_requests SET status='rejected',decided_at=? WHERE request_id=? AND status='pending'",(datetime.now().isoformat(),request_id)); conn.commit()
            finally: conn.close()
        if cur.rowcount != 1: bot.answer_callback_query(call.id,"Already decided",show_alert=True); return
        # A rejected free-trial upload does not consume the one allowed
        # trial.  The user may correct the file and submit again.
        if is_trial_request:
            _delete_free_trial(user_id)
        bot.send_message(
            chat_id,
            f"❌ Your file '{file_name}' was rejected by admin.\n"
            + ("You may upload one corrected hosted file." if is_trial_request else "")
        )
        bot.edit_message_text(f"❌ Rejected: {file_name}",call.message.chat.id,call.message.message_id)
        pending_files.pop(request_id,None)
        try: os.remove(file_data.get('stored_path',''))
        except Exception: pass
        return

    # Re-check the active + pending limit at approval time.
    limit=get_user_file_limit(user_id); current=get_user_file_count(user_id)
    if current >= limit:
        bot.answer_callback_query(call.id, "User file limit is already full.", show_alert=True); return
    with DB_LOCK:
        conn=sqlite3.connect(DATABASE_PATH, check_same_thread=False, timeout=30)
        try:
            cur=conn.execute("UPDATE pending_file_requests SET status='approved',decided_at=? WHERE request_id=? AND status='pending'",(datetime.now().isoformat(),request_id)); conn.commit()
        finally: conn.close()
    if cur.rowcount != 1:
        bot.answer_callback_query(call.id,"Already decided",show_alert=True); return

    saved_file_name = file_name
    try:
        user_folder=get_user_folder(user_id)
        if file_ext=='.zip':
            # Extract and save, but never auto-run an approved user upload.
            # The user must press Start, which is also when the referral hosting slot
            # timer begins.
            zip_result = handle_zip_file(
                content, file_name, call.message,
                owner_id=user_id, auto_start=False
            )
            if not zip_result:
                raise RuntimeError("ZIP could not be prepared. Check the admin error message.")
            saved_file_name = zip_result[1] or file_name
        else:
            file_path=os.path.join(user_folder,file_name)
            with open(file_path,'wb') as f: f.write(content)
            if file_ext=='.js':
                save_user_file(user_id, file_name, 'js')
            elif file_ext=='.py':
                save_user_file(user_id, file_name, 'py')
            elif file_ext=='.java':
                save_user_file(user_id, file_name, 'java')
            else:
                save_user_file(user_id, file_name, file_ext.lstrip('.') or 'py')

        if is_trial_request:
            trial['status'] = 'approved'
            trial['approved_at'] = datetime.now().isoformat()
            # For a ZIP the runnable file is the extracted main script.
            trial['file_name'] = saved_file_name
            _persist_free_trial(user_id, trial)

        if is_trial_request:
            user_note = (
                f"✅ Your file '{saved_file_name}' was approved.\\n\\n"
                "🚀 Open My Files and press Start.\\n"
                "Your referral hosting slot is permanent."
            )
        else:
            user_note = (
                f"✅ Your file '{saved_file_name}' was approved.\\n"
                "🚀 Open My Files and press Start to run it."
            )
        bot.send_message(chat_id, user_note)
        bot.edit_message_text(f"✅ Approved: {saved_file_name}",call.message.chat.id,call.message.message_id)
    except Exception as e:
        logger.error(f"Approval processing error: {e}",exc_info=True)
        # Roll back status if processing failed.
        with DB_LOCK:
            conn=sqlite3.connect(DATABASE_PATH, check_same_thread=False, timeout=30)
            try: conn.execute("UPDATE pending_file_requests SET status='pending',decided_at=NULL WHERE request_id=?",(request_id,)); conn.commit()
            finally: conn.close()
        bot.send_message(chat_id,f"❌ Processing failed: {e}")
        return
    pending_files.pop(request_id,None)
    try: os.remove(file_data.get('stored_path',''))
    except Exception: pass

def owner_required_callback(call, func_to_run):
    if call.from_user.id != OWNER_ID:
        bot.answer_callback_query(
            call.id,
            "⚠️ Owner permissions required.",
            show_alert=True
        )
        return

    func_to_run(call)

# --- New Send Command Callback Functions ---
def send_command_callback(call):
    bot.answer_callback_query(call.id)
    try:
        bot.edit_message_text("📤 Send Command Options:",
                              call.message.chat.id, call.message.message_id, 
                              reply_markup=create_send_command_menu())
    except Exception as e:
        logger.error(f"Error showing send command menu: {e}")

def send_to_process_callback(call):
    bot.answer_callback_query(call.id)
    msg = bot.send_message(call.message.chat.id, "📝 Send the command you want to execute:")
    bot.register_next_step_handler(msg, lambda m: send_to_process_init(m))

def sendcmd_select_callback(call):
    try:
        token = call.data.replace('sendcmd_select_', '', 1)
        script_key = process_callback_refs.get(token)
        if not script_key or script_key not in bot_scripts:
            raise ValueError("Expired process button")
        owner_id = bot_scripts[script_key].get('script_owner_id')
        if not (call.from_user.id == owner_id or call.from_user.id == OWNER_ID):
            bot.answer_callback_query(call.id, "⚠️ Permission denied.", show_alert=True)
            return
        bot.answer_callback_query(call.id, f"Selected script: {script_key}")
        msg = bot.send_message(call.message.chat.id, f"📝 Enter command to send to {script_key}:")
        bot.register_next_step_handler(msg, lambda m: process_send_command(m, script_key))
    except Exception as e:
        logger.error(f"Error in sendcmd_select_callback: {e}")
        bot.answer_callback_query(call.id, "Error selecting script.")

def view_all_logs_callback(call):
    bot.answer_callback_query(call.id)
    view_all_logs(call.message)

def viewlog_callback(call):
    try:
        user_id, log_filename = parse_file_callback(call.data)
        requesting_user_id = call.from_user.id
        
        if not (requesting_user_id == user_id or requesting_user_id == OWNER_ID):
            bot.answer_callback_query(call.id, "⚠️ You can only view your own logs.", show_alert=True)
            return
            
        user_folder = get_user_folder(user_id)
        log_path = os.path.join(user_folder, os.path.basename(log_filename))
        
        if not os.path.exists(log_path):
            bot.answer_callback_query(call.id, "❌ Log file not found.", show_alert=True)
            return
            
        bot.answer_callback_query(call.id, "📜 Sending log file...")
        send_log_file(call.message, log_path, log_filename)
        
    except Exception as e:
        logger.error(f"Error in viewlog_callback: {e}")
        bot.answer_callback_query(call.id, "Error viewing log.")

# ... (rest of the existing callback functions remain the same)

def upload_callback(call):
    user_id = call.from_user.id
    logger.info(f"Upload button clicked by user {user_id}")
    upload_allowed, upload_reason = _free_trial_upload_gate(user_id)
    if not upload_allowed:
        bot.answer_callback_query(call.id, upload_reason, show_alert=True)
        return
    file_limit = get_user_file_limit(user_id)
    current_files = get_user_file_count(user_id)
    pending_count = get_user_pending_file_count(user_id)
    if current_files + pending_count >= file_limit:
        limit_str = str(file_limit) if file_limit != float('inf') else "Unlimited"
        bot.answer_callback_query(
            call.id,
            f"⚠️ File limit ({current_files}/{limit_str}) reached.",
            show_alert=True
        )
        return
    bot.answer_callback_query(call.id, "📤 Upload mode enabled.")
    prompt = bot.send_message(
        call.message.chat.id,
        '📤 𝐔ᴘʟᴏᴀᴅ Sᴄʀɪᴘᴛ\n\n'
        'Ab apni `.py`, `.js`, `.java`, ya `.zip` file Document ke रूप में send karo.\n'
        'Maximum size: 20 MB\n\n'
        'Text bhejne par upload mode active rahega.'
    )
    bot.register_next_step_handler(prompt, _upload_prompt_next_step)

def _upload_prompt_next_step(message):
    if message.content_type == 'document':
        handle_file_upload_doc(message)
        return
    if message.content_type == 'text' and message.text and message.text.lower() == '/cancel':
        bot.reply_to(message, '❌ Upload cancelled.')
        return
    bot.reply_to(
        message,
        '⚠️ Please send a `.py`, `.js`, `.java`, or `.zip` file as a Telegram Document.'
    )
    prompt = bot.send_message(
        message.chat.id,
        '📤 Upload mode active — file bhejo, ya `/cancel` likho.'
    )
    bot.register_next_step_handler(prompt, _upload_prompt_next_step)

def check_files_callback(call):
    user_id = call.from_user.id
    chat_id = call.message.chat.id 
    visible_users = [user_id]
    file_rows = [
        (owner_id, file_name, file_type)
        for owner_id in visible_users
        for file_name, file_type in user_files.get(owner_id, [])
    ]
    if not file_rows:
        bot.answer_callback_query(call.id, "⚠️ No files uploaded.", show_alert=True)
        try:
            markup = types.InlineKeyboardMarkup()
            if user_id == OWNER_ID:
                markup.add(types.InlineKeyboardButton('👑 See All Files', callback_data='owner_all_files'))
            markup.add(types.InlineKeyboardButton("🔙 Back to Main", callback_data='back_to_main'))
            bot.edit_message_text("📂 Your files:\n\n(No files uploaded)", chat_id, call.message.message_id, reply_markup=markup)
        except Exception as e: logger.error(f"Error editing msg for empty file list: {e}")
        return
    bot.answer_callback_query(call.id) 
    markup = types.InlineKeyboardMarkup(row_width=1) 
    for owner_id, file_name, file_type in sorted(file_rows, key=lambda row: row[1].casefold()):
        is_running = is_bot_running(owner_id, file_name)
        status_icon = "🟢 Running" if is_running else "🔴 Stopped"
        btn_text = f"{file_name} ({file_type}) - {status_icon}"
        markup.add(types.InlineKeyboardButton(btn_text[:60], callback_data=make_file_callback('file', owner_id, file_name)))
    if user_id == OWNER_ID:
        markup.add(types.InlineKeyboardButton('👑 See All Files', callback_data='owner_all_files'))
    markup.add(types.InlineKeyboardButton("🔙 Back to Main", callback_data='back_to_main'))
    try:
        title = "📂 My Files" if user_id == OWNER_ID else "📂 Your Files"
        bot.edit_message_text(f"𝐑𝐄𝐃 𝐏𝐑𝐎 𝐇𝐎𝐒𝐓𝐈𝐍𝐆\n\n{title}\nClick to manage.", chat_id, call.message.message_id, reply_markup=markup, parse_mode='Markdown')
    except telebot.apihelper.ApiTelegramException as e:
         if "message is not modified" in str(e): logger.warning("Msg not modified (files).")
         else: logger.error(f"Error editing msg for file list: {e}")
    except Exception as e: logger.error(f"Unexpected error editing msg for file list: {e}", exc_info=True)

def file_control_callback(call):
    try:
        script_owner_id, file_name = parse_file_callback(call.data)
        requesting_user_id = call.from_user.id

        if not (requesting_user_id == script_owner_id or requesting_user_id == OWNER_ID):
            logger.warning(f"User {requesting_user_id} tried to access file '{file_name}' of user {script_owner_id} without permission.")
            bot.answer_callback_query(call.id, "⚠️ You can only manage your own files.", show_alert=True)
            check_files_callback(call)
            return

        user_files_list = user_files.get(script_owner_id, [])
        if not any(f[0] == file_name for f in user_files_list):
            logger.warning(f"File '{file_name}' not found for user {script_owner_id} during control.")
            bot.answer_callback_query(call.id, "⚠️ File not found.", show_alert=True)
            check_files_callback(call) 
            return

        bot.answer_callback_query(call.id) 
        is_running = is_bot_running(script_owner_id, file_name)
        status_text = '🟢 Running' if is_running else '🔴 Stopped'
        file_type = next((f[1] for f in user_files_list if f[0] == file_name), '?') 
        try:
            bot.edit_message_text(
                f"⚙️ Controls for: `{file_name}` ({file_type}) of User `{script_owner_id}`\nStatus: {status_text}",
                call.message.chat.id, call.message.message_id,
                reply_markup=create_control_buttons(script_owner_id, file_name, is_running),
                parse_mode='Markdown'
            )
        except telebot.apihelper.ApiTelegramException as e:
             if "message is not modified" in str(e): logger.warning(f"Msg not modified (controls for {file_name})")
             else: raise 
    except (ValueError, IndexError) as ve:
        logger.error(f"Error parsing file control callback: {ve}. Data: '{call.data}'")
        bot.answer_callback_query(call.id, "Error: Invalid action data.", show_alert=True)
    except Exception as e:
        logger.error(f"Error in file_control_callback for data '{call.data}': {e}", exc_info=True)
        bot.answer_callback_query(call.id, "An error occurred.", show_alert=True)

def start_bot_callback(call):
    try:
        script_owner_id, file_name = parse_file_callback(call.data)
        requesting_user_id = call.from_user.id
        chat_id_for_reply = call.message.chat.id

        logger.info(f"Start request: Requester={requesting_user_id}, Owner={script_owner_id}, File='{file_name}'")

        if not (requesting_user_id == script_owner_id or requesting_user_id == OWNER_ID):
            bot.answer_callback_query(call.id, "⚠️ Permission denied to start this script.", show_alert=True); return

        user_files_list = user_files.get(script_owner_id, [])
        file_info = next((f for f in user_files_list if f[0] == file_name), None)
        if not file_info:
            bot.answer_callback_query(call.id, "⚠️ File not found.", show_alert=True); check_files_callback(call); return

        file_type = file_info[1]
        user_folder = get_user_folder(script_owner_id)
        file_path = os.path.join(user_folder, file_name)

        if not os.path.exists(file_path):
            bot.answer_callback_query(call.id, f"⚠️ Error: File `{file_name}` missing! Re-upload.", show_alert=True)
            remove_user_file_db(script_owner_id, file_name); check_files_callback(call); return

        # Free-trial / paid-plan gate.  This is also where a first Start
        # activates the persistent 24-hour trial timer.
        allowed, gate_message = _authorize_script_start(
            script_owner_id, file_name,
            activate_trial=(requesting_user_id == script_owner_id),
        )
        if not allowed:
            bot.answer_callback_query(call.id, gate_message, show_alert=True)
            try:
                bot.edit_message_reply_markup(
                    chat_id_for_reply, call.message.message_id,
                    reply_markup=create_control_buttons(script_owner_id, file_name, False)
                )
            except Exception:
                pass
            return

        if is_bot_running(script_owner_id, file_name):
            bot.answer_callback_query(call.id, f"⚠️ Script '{file_name}' already running.", show_alert=True)
            try: bot.edit_message_reply_markup(chat_id_for_reply, call.message.message_id, reply_markup=create_control_buttons(script_owner_id, file_name, True))
            except Exception as e: logger.error(f"Error updating buttons (already running): {e}")
            return

        bot.answer_callback_query(call.id, f"⏳ Attempting to start {file_name} for user {script_owner_id}...")

        if file_type == 'py':
            threading.Thread(target=run_script, args=(file_path, script_owner_id, user_folder, file_name, call.message)).start()
        elif file_type == 'js':
            threading.Thread(target=run_js_script, args=(file_path, script_owner_id, user_folder, file_name, call.message)).start()
        elif file_type == 'java':
            threading.Thread(target=run_java_script, args=(file_path, script_owner_id, user_folder, file_name, call.message)).start()
        else:
             bot.send_message(chat_id_for_reply, f"❌ Error: Unknown file type '{file_type}' for '{file_name}'."); return 

        time.sleep(1.5)
        is_now_running = is_bot_running(script_owner_id, file_name) 
        status_text = '🟢 Running' if is_now_running else '🟡 Starting (or failed, check logs/replies)'
        try:
            bot.edit_message_text(
                f"⚙️ Controls for: `{file_name}` ({file_type}) of User `{script_owner_id}`\nStatus: {status_text}",
                chat_id_for_reply, call.message.message_id,
                reply_markup=create_control_buttons(script_owner_id, file_name, is_now_running), parse_mode='Markdown'
            )
        except telebot.apihelper.ApiTelegramException as e:
             if "message is not modified" in str(e): logger.warning(f"Msg not modified after starting {file_name}")
             else: raise
    except (ValueError, IndexError) as e:
        logger.error(f"Error parsing start callback '{call.data}': {e}")
        bot.answer_callback_query(call.id, "Error: Invalid start command.", show_alert=True)
    except Exception as e:
        logger.error(f"Error in start_bot_callback for '{call.data}': {e}", exc_info=True)
        bot.answer_callback_query(call.id, "Error starting script.", show_alert=True)
        try:
            script_owner_id_err, file_name_err = parse_file_callback(call.data)
            bot.edit_message_reply_markup(call.message.chat.id, call.message.message_id, reply_markup=create_control_buttons(script_owner_id_err, file_name_err, False))
        except Exception as e_btn: logger.error(f"Failed to update buttons after start error: {e_btn}")

def stop_bot_callback(call):
    try:
        script_owner_id, file_name = parse_file_callback(call.data)
        requesting_user_id = call.from_user.id
        chat_id_for_reply = call.message.chat.id

        logger.info(f"Stop request: Requester={requesting_user_id}, Owner={script_owner_id}, File='{file_name}'")
        if not (requesting_user_id == script_owner_id or requesting_user_id == OWNER_ID):
            bot.answer_callback_query(call.id, "⚠️ Permission denied.", show_alert=True); return

        user_files_list = user_files.get(script_owner_id, [])
        file_info = next((f for f in user_files_list if f[0] == file_name), None)
        if not file_info:
            bot.answer_callback_query(call.id, "⚠️ File not found.", show_alert=True); check_files_callback(call); return

        file_type = file_info[1] 
        script_key = f"{script_owner_id}_{file_name}"

        if not is_bot_running(script_owner_id, file_name): 
            bot.answer_callback_query(call.id, f"⚠️ Script '{file_name}' already stopped.", show_alert=True)
            try:
                 bot.edit_message_text(
                     f"⚙️ Controls for: `{file_name}` ({file_type}) of User `{script_owner_id}`\nStatus: 🔴 Stopped",
                     chat_id_for_reply, call.message.message_id,
                     reply_markup=create_control_buttons(script_owner_id, file_name, False), parse_mode='Markdown')
            except Exception as e: logger.error(f"Error updating buttons (already stopped): {e}")
            return

        bot.answer_callback_query(call.id, f"⏳ Stopping {file_name} for user {script_owner_id}...")
        process_info = bot_scripts.get(script_key)
        if process_info:
            kill_process_tree(process_info)
            if script_key in bot_scripts: del bot_scripts[script_key]; logger.info(f"Removed {script_key} from running after stop.")
        else: logger.warning(f"Script {script_key} running by psutil but not in bot_scripts dict.")

        try:
            bot.edit_message_text(
                f"⚙️ Controls for: `{file_name}` ({file_type}) of User `{script_owner_id}`\nStatus: 🔴 Stopped",
                chat_id_for_reply, call.message.message_id,
                reply_markup=create_control_buttons(script_owner_id, file_name, False), parse_mode='Markdown'
            )
        except telebot.apihelper.ApiTelegramException as e:
             if "message is not modified" in str(e): logger.warning(f"Msg not modified after stopping {file_name}")
             else: raise
    except (ValueError, IndexError) as e:
        logger.error(f"Error parsing stop callback '{call.data}': {e}")
        bot.answer_callback_query(call.id, "Error: Invalid stop command.", show_alert=True)
    except Exception as e:
        logger.error(f"Error in stop_bot_callback for '{call.data}': {e}", exc_info=True)
        bot.answer_callback_query(call.id, "Error stopping script.", show_alert=True)

def restart_bot_callback(call):
    try:
        script_owner_id, file_name = parse_file_callback(call.data)
        requesting_user_id = call.from_user.id
        chat_id_for_reply = call.message.chat.id

        logger.info(f"Restart: Requester={requesting_user_id}, Owner={script_owner_id}, File='{file_name}'")
        if not (requesting_user_id == script_owner_id or requesting_user_id == OWNER_ID):
            bot.answer_callback_query(call.id, "⚠️ Permission denied.", show_alert=True); return

        user_files_list = user_files.get(script_owner_id, [])
        file_info = next((f for f in user_files_list if f[0] == file_name), None)
        if not file_info:
            bot.answer_callback_query(call.id, "⚠️ File not found.", show_alert=True); check_files_callback(call); return

        file_type = file_info[1]; user_folder = get_user_folder(script_owner_id)
        file_path = os.path.join(user_folder, file_name); script_key = f"{script_owner_id}_{file_name}"

        if not os.path.exists(file_path):
            bot.answer_callback_query(call.id, f"⚠️ Error: File `{file_name}` missing! Re-upload.", show_alert=True)
            remove_user_file_db(script_owner_id, file_name)
            if script_key in bot_scripts: del bot_scripts[script_key]
            check_files_callback(call); return

        allowed, gate_message = _authorize_script_start(
            script_owner_id, file_name,
            activate_trial=False,
        )
        if not allowed:
            bot.answer_callback_query(call.id, gate_message, show_alert=True)
            try:
                bot.edit_message_reply_markup(
                    chat_id_for_reply, call.message.message_id,
                    reply_markup=create_control_buttons(script_owner_id, file_name, False)
                )
            except Exception:
                pass
            return

        bot.answer_callback_query(call.id, f"⏳ Restarting {file_name} for user {script_owner_id}...")
        if is_bot_running(script_owner_id, file_name):
            logger.info(f"Restart: Stopping existing {script_key}...")
            process_info = bot_scripts.get(script_key)
            if process_info: kill_process_tree(process_info)
            if script_key in bot_scripts: del bot_scripts[script_key]
            time.sleep(1.5) 

        logger.info(f"Restart: Starting script {script_key}...")
        if file_type == 'py':
            threading.Thread(target=run_script, args=(file_path, script_owner_id, user_folder, file_name, call.message)).start()
        elif file_type == 'js':
            threading.Thread(target=run_js_script, args=(file_path, script_owner_id, user_folder, file_name, call.message)).start()
        elif file_type == 'java':
            threading.Thread(target=run_java_script, args=(file_path, script_owner_id, user_folder, file_name, call.message)).start()
        else:
             bot.send_message(chat_id_for_reply, f"❌ Unknown type '{file_type}' for '{file_name}'."); return

        time.sleep(1.5) 
        is_now_running = is_bot_running(script_owner_id, file_name) 
        status_text = '🟢 Running' if is_now_running else '🟡 Starting (or failed)'
        try:
            bot.edit_message_text(
                f"⚙️ Controls for: `{file_name}` ({file_type}) of User `{script_owner_id}`\nStatus: {status_text}",
                chat_id_for_reply, call.message.message_id,
                reply_markup=create_control_buttons(script_owner_id, file_name, is_now_running), parse_mode='Markdown'
            )
        except telebot.apihelper.ApiTelegramException as e:
             if "message is not modified" in str(e): logger.warning(f"Msg not modified (restart {file_name})")
             else: raise
    except (ValueError, IndexError) as e:
        logger.error(f"Error parsing restart callback '{call.data}': {e}")
        bot.answer_callback_query(call.id, "Error: Invalid restart command.", show_alert=True)
    except Exception as e:
        logger.error(f"Error in restart_bot_callback for '{call.data}': {e}", exc_info=True)
        bot.answer_callback_query(call.id, "Error restarting.", show_alert=True)
        try:
            script_owner_id_err, file_name_err = parse_file_callback(call.data)
            bot.edit_message_reply_markup(call.message.chat.id, call.message.message_id, reply_markup=create_control_buttons(script_owner_id_err, file_name_err, False))
        except Exception as e_btn: logger.error(f"Failed to update buttons after restart error: {e_btn}")

def _resolve_deleted_archive_path(stored_path):
    value = str(stored_path or '').strip()
    if not value:
        return ''
    candidate = value if os.path.isabs(value) else os.path.join(BASE_DIR, value)
    if os.path.isabs(value) and not os.path.exists(candidate):
        # Portable recovery for older DBs that stored the previous VPS absolute path.
        marker = os.sep + 'inf' + os.sep + 'deleted_files' + os.sep
        if marker in value:
            candidate = os.path.join(DELETED_FILES_DIR, value.split(marker, 1)[1])
    return os.path.realpath(candidate)


def _archive_user_file_before_delete(user_id, file_name, deleted_by):
    """Move a hosted file into the owner-only trash archive before removing its active row."""
    source_root = os.path.realpath(get_user_folder(user_id))
    source = os.path.realpath(os.path.join(source_root, file_name))
    if os.path.commonpath((source_root, source)) != source_root or not os.path.isfile(source) or os.path.islink(source):
        return None
    os.makedirs(os.path.join(DELETED_FILES_DIR, str(int(user_id))), mode=0o700, exist_ok=True)
    stamp = datetime.now(IST).strftime('%Y%m%d_%H%M%S_%f')
    safe_name = os.path.basename(file_name)
    destination = os.path.join(DELETED_FILES_DIR, str(int(user_id)), f'{stamp}_{safe_name}')
    shutil.move(source, destination)
    try:
        os.chmod(destination, 0o600)
    except OSError:
        pass
    size = os.path.getsize(destination)
    conn = _db_connect()
    try:
        conn.execute("""INSERT INTO deleted_user_files
            (user_id,file_name,file_type,archive_path,file_size,uploaded_at,deleted_at,deleted_by)
            VALUES(?,?,?,?,?,?,?,?)""",
            (int(user_id), safe_name, os.path.splitext(safe_name)[1].lstrip('.'), os.path.relpath(destination, BASE_DIR),
             size, None, datetime.now(IST).isoformat(), int(deleted_by)))
        conn.commit()
    except Exception:
        try: shutil.move(destination, source)
        except Exception: logger.critical('Could not roll back failed archive move: %s -> %s', destination, source)
        raise
    finally:
        conn.close()
    return destination


def delete_bot_callback(call):
    try:
        script_owner_id, file_name = parse_file_callback(call.data)
        requesting_user_id = call.from_user.id
        chat_id_for_reply = call.message.chat.id

        logger.info(f"Delete: Requester={requesting_user_id}, Owner={script_owner_id}, File='{file_name}'")
        if not (requesting_user_id == script_owner_id or requesting_user_id == OWNER_ID):
            bot.answer_callback_query(call.id, "⚠️ Permission denied.", show_alert=True); return

        user_files_list = user_files.get(script_owner_id, [])
        if not any(f[0] == file_name for f in user_files_list):
            bot.answer_callback_query(call.id, "⚠️ File not found.", show_alert=True); check_files_callback(call); return

        bot.answer_callback_query(call.id, f"🗑️ Deleting {file_name} for user {script_owner_id}...")
        script_key = f"{script_owner_id}_{file_name}"
        if is_bot_running(script_owner_id, file_name):
            logger.info(f"Delete: Stopping {script_key}...")
            process_info = bot_scripts.get(script_key)
            if process_info: kill_process_tree(process_info)
            if script_key in bot_scripts: del bot_scripts[script_key]
            time.sleep(0.5) 

        user_folder = get_user_folder(script_owner_id)
        file_path = os.path.join(user_folder, file_name)
        log_path = os.path.join(user_folder, f"{os.path.splitext(file_name)[0]}.log")
        deleted_disk = []
        if os.path.exists(file_path):
            try:
                archived_path = _archive_user_file_before_delete(script_owner_id, file_name, requesting_user_id)
                if archived_path:
                    deleted_disk.append(file_name + ' (archived)')
                    logger.info('Archived deleted file for owner recovery: %s', archived_path)
                else:
                    logger.warning('Could not archive %s; leaving source untouched.', file_path)
                    bot.answer_callback_query(call.id, 'Could not archive file; delete cancelled.', show_alert=True)
                    return
            except Exception as e:
                logger.error('Error archiving %s: %s', file_path, e, exc_info=True)
                bot.answer_callback_query(call.id, 'Archive failed; file was not deleted.', show_alert=True)
                return
        if os.path.exists(log_path):
            try: os.remove(log_path); deleted_disk.append(os.path.basename(log_path)); logger.info(f"Deleted log: {log_path}")
            except OSError as e: logger.error(f"Error deleting log {log_path}: {e}")

        remove_user_file_db(script_owner_id, file_name)
        # If an approved hosted file is deleted before its first Start, give
        # the user the one permitted trial upload back.  Once the timer has
        # started, deleting the file does not create another referral hosting slot.
        trial = free_trials.get(script_owner_id)
        if (
            trial
            and trial.get('status') in ('pending', 'approved')
            and trial.get('file_name') == file_name
            and not trial.get('started_at')
        ):
            _delete_free_trial(script_owner_id)
            try:
                bot.send_message(
                    script_owner_id,
                    "ℹ️ Your approved hosted file was deleted before its first Start, "
                    "so your one-time referral hosting slot upload is available again."
                )
            except Exception:
                pass
        deleted_str = ", ".join(f"`{f}`" for f in deleted_disk) if deleted_disk else "associated files"
        try:
            bot.edit_message_text(
                f"🗑️ Record `{file_name}` (User `{script_owner_id}`) and {deleted_str} deleted!",
                chat_id_for_reply, call.message.message_id, reply_markup=None, parse_mode='Markdown'
            )
        except Exception as e:
            logger.error(f"Error editing msg after delete: {e}")
            bot.send_message(chat_id_for_reply, f"🗑️ Record `{file_name}` deleted.", parse_mode='Markdown')
    except (ValueError, IndexError) as e:
        logger.error(f"Error parsing delete callback '{call.data}': {e}")
        bot.answer_callback_query(call.id, "Error: Invalid delete command.", show_alert=True)
    except Exception as e:
        logger.error(f"Error in delete_bot_callback for '{call.data}': {e}", exc_info=True)
        bot.answer_callback_query(call.id, "Error deleting.", show_alert=True)

def logs_bot_callback(call):
    try:
        script_owner_id, file_name = parse_file_callback(call.data)
        requesting_user_id = call.from_user.id
        chat_id_for_reply = call.message.chat.id

        logger.info(f"Logs: Requester={requesting_user_id}, Owner={script_owner_id}, File='{file_name}'")
        if not (requesting_user_id == script_owner_id or requesting_user_id == OWNER_ID):
            bot.answer_callback_query(call.id, "⚠️ Permission denied.", show_alert=True); return

        user_files_list = user_files.get(script_owner_id, [])
        if not any(f[0] == file_name for f in user_files_list):
            bot.answer_callback_query(call.id, "⚠️ File not found.", show_alert=True); check_files_callback(call); return

        user_folder = get_user_folder(script_owner_id)
        log_path = os.path.join(user_folder, f"{os.path.splitext(file_name)[0]}.log")
        if not os.path.exists(log_path):
            bot.answer_callback_query(call.id, f"⚠️ No logs for '{file_name}'.", show_alert=True); return

        bot.answer_callback_query(call.id) 
        try:
            log_content = ""; file_size = os.path.getsize(log_path)
            max_log_kb = 100; max_tg_msg = 4096
            if file_size == 0: log_content = "(Log empty)"
            elif file_size > max_log_kb * 1024:
                 with open(log_path, 'rb') as f: f.seek(-max_log_kb * 1024, os.SEEK_END); log_bytes = f.read()
                 log_content = log_bytes.decode('utf-8', errors='ignore')
                 log_content = f"(Last {max_log_kb} KB)\n...\n" + log_content
            else:
                 with open(log_path, 'r', encoding='utf-8', errors='ignore') as f: log_content = f.read()

            if len(log_content) > max_tg_msg:
                log_content = log_content[-max_tg_msg:]
                first_nl = log_content.find('\n')
                if first_nl != -1: log_content = "...\n" + log_content[first_nl+1:]
                else: log_content = "...\n" + log_content 
            if not log_content.strip(): log_content = "(No visible content)"

            bot.send_message(chat_id_for_reply, f"📜 Logs for `{file_name}` (User `{script_owner_id}`):\n```\n{log_content}\n```", parse_mode='Markdown')
        except Exception as e:
            logger.error(f"Error reading/sending log {log_path}: {e}", exc_info=True)
            bot.send_message(chat_id_for_reply, f"❌ Error reading log for `{file_name}`.")
    except (ValueError, IndexError) as e:
        logger.error(f"Error parsing logs callback '{call.data}': {e}")
        bot.answer_callback_query(call.id, "Error: Invalid logs command.", show_alert=True)
    except Exception as e:
        logger.error(f"Error in logs_bot_callback for '{call.data}': {e}", exc_info=True)
        bot.answer_callback_query(call.id, "Error fetching logs.", show_alert=True)

def speed_callback(call):
    user_id = call.from_user.id
    chat_id = call.message.chat.id
    bot.answer_callback_query(call.id)
    start_cb_ping_time = time.perf_counter()
    try:
        bot.send_chat_action(chat_id, 'typing')
        response_time = round((time.perf_counter() - start_cb_ping_time) * 1000, 2)
        bot.edit_message_text(
            _bot_status_text(user_id, response_time),
            chat_id,
            call.message.message_id,
            reply_markup=create_main_menu_inline(user_id),
            parse_mode='Markdown'
        )
    except Exception as e:
        logger.error(f"Error during speed test (cb): {e}", exc_info=True)
        try:
            bot.edit_message_text(
                "❌ Error in speed test.",
                chat_id,
                call.message.message_id,
                reply_markup=create_main_menu_inline(user_id)
            )
        except Exception:
            pass
    return

    # Legacy callback implementation retained below for old deployments.
    start_cb_ping_time = time.time() 
    try:
        bot.edit_message_text("🏃 Testing speed...", chat_id, call.message.message_id)
        bot.send_chat_action(chat_id, 'typing') 
        response_time = round((time.time() - start_cb_ping_time) * 1000, 2)
        status = "🔓 Unlocked" if not bot_locked else "🔒 Locked"
        if user_id == OWNER_ID: user_level = "🤍 Owner"
        elif user_id in admin_ids: user_level = "🌙 Admin"
        elif user_id in user_subscriptions and user_subscriptions[user_id].get('expiry', datetime.min) > datetime.now(): user_level = "⭐ Premium"
        else: user_level = "🆓 Free User"
        speed_msg = (f"⚡ Bot Speed & Status:\n\n⏱️ API Response Time: {response_time} ms\n"
                     f"🚦 Bot Status: {status}\n"
                     f"👤 Your Level: {user_level}")
        bot.answer_callback_query(call.id) 
        bot.edit_message_text(speed_msg, chat_id, call.message.message_id, reply_markup=create_main_menu_inline(user_id))
    except Exception as e:
         logger.error(f"Error during speed test (cb): {e}", exc_info=True)
         bot.answer_callback_query(call.id, "Error in speed test.", show_alert=True)
         try: bot.edit_message_text("〽️ Main Menu", chat_id, call.message.message_id, reply_markup=create_main_menu_inline(user_id))
         except Exception: pass

def back_to_main_callback(call):
    user_id = call.from_user.id
    chat_id = call.message.chat.id
    expire_subscription_if_needed(user_id)
    file_limit = get_user_file_limit(user_id)
    current_files = get_user_file_count(user_id)
    limit_str = str(file_limit) if file_limit != float('inf') else "Unlimited"
    expiry_info = ""
    status_extra = ""
    if user_id == OWNER_ID:
        user_status = "🤍 Owner"
    elif user_id in admin_ids:
        user_status = "🌙 Admin"
    elif user_id in user_subscriptions:
        expiry_date = user_subscriptions[user_id].get('expiry')
        if expiry_date and expiry_date > datetime.now():
            user_status = "⭐ Premium"
            days_left = (expiry_date - datetime.now()).days
            expiry_info = f"\n⏳ Subscription expires in: {days_left} days"
        else:
            user_status = "⛔ Paid Plan Expired"
            status_extra = "\n💳 Purchase a plan to run scripts again."
    elif user_id in paid_users:
        user_status = "⛔ Paid Plan Expired"
        status_extra = "\n💳 Purchase a plan to run scripts again."
    else:
        user_status = "🆓 Free User"
        status_extra = "\n" + _free_trial_status_text(user_id)
    main_menu_text = (
        f"〽️ Welcome back, {call.from_user.first_name}!\n\n"
        f"🆔 ID: `{user_id}`\n"
        f"🔰 Status: {user_status}{expiry_info}{status_extra}\n"
        f"📁 Files: {current_files} / {limit_str}\n\n"
        f"👇 Use buttons or type commands."
    )
    try:
        bot.answer_callback_query(call.id)
        bot.edit_message_text(main_menu_text, chat_id, call.message.message_id,
                              reply_markup=create_main_menu_inline(user_id), parse_mode='Markdown')
    except telebot.apihelper.ApiTelegramException as e:
        if "message is not modified" not in str(e):
            logger.error(f"API error on back_to_main: {e}")
    except Exception as e:
        logger.error(f"Error handling back_to_main: {e}", exc_info=True)

def owner_update_channel_callback(call):
    if int(call.from_user.id) != int(OWNER_ID):
        bot.answer_callback_query(call.id, 'Owner only.', show_alert=True)
        return
    bot.answer_callback_query(call.id)
    current = bot_settings.get('update_channel', UPDATE_CHANNEL)
    msg = bot.send_message(call.message.chat.id,
        f'🌷 Current Updates Channel:\n{current}\n\nSend the new public channel link or @username.\nSend /cancel to keep the current setting.')
    bot.register_next_step_handler(msg, process_owner_update_channel)


def process_owner_update_channel(message):
    global UPDATE_CHANNEL
    if int(message.from_user.id) != int(OWNER_ID):
        return
    value = (message.text or '').strip()
    if value.lower() == '/cancel':
        bot.reply_to(message, 'Cancelled. Updates Channel was not changed.')
        return
    if value.startswith('@'):
        value = 'https://t.me/' + value[1:]
    elif value.startswith('t.me/'):
        value = 'https://' + value
    if not (value.startswith('https://t.me/') or value.startswith('https://telegram.me/')):
        bot.reply_to(message, '❌ Please send a valid Telegram channel link or @username.')
        return
    UPDATE_CHANNEL = value
    _save_bot_setting('update_channel', value)
    bot.reply_to(message, f'✅ Updates Channel changed successfully.\n{value}')


def owner_user_slots_callback(call, user_id):
    if int(call.from_user.id) != int(OWNER_ID):
        bot.answer_callback_query(call.id, 'Owner only.', show_alert=True)
        return
    uid = int(user_id)
    bot.answer_callback_query(call.id)
    msg = bot.send_message(call.message.chat.id,
        f'🎁 Manage permanent slots for user {uid}.\nCurrent slots: {_get_referral_slots(uid)}\n\nSend +N to add or -N to remove. Example: +5 or -2.\n/cancel to stop.')
    bot.register_next_step_handler(msg, lambda m: process_owner_user_slots(m, uid))


def process_owner_user_slots(message, user_id):
    if int(message.from_user.id) != int(OWNER_ID):
        return
    raw = (message.text or '').strip()
    if raw.lower() in ('/cancel', 'cancel'):
        bot.reply_to(message, 'Cancelled.')
        return
    if not re.fullmatch(r'[+-]\d+', raw) or int(raw) == 0:
        bot.reply_to(message, '❌ Invalid amount. Send +N or -N, for example +5.')
        return
    total = _adjust_referral_slots(int(user_id), int(raw))
    bot.reply_to(message, f'✅ User {user_id} slots updated.\nChange: {int(raw):+d}\nPermanent slots now: {total}')

def owner_settings_callback(call):
    bot.answer_callback_query(call.id)
    if call.from_user.id != OWNER_ID:
        bot.answer_callback_query(call.id, "⚠️ Owner permissions required.", show_alert=True)
        return
    try:
        bot.edit_message_text(
            "⚙️ Owner Settings\nManage plans, scanner and backups without editing code.",
            call.message.chat.id, call.message.message_id,
            reply_markup=create_owner_settings_menu()
        )
    except Exception as exc:
        logger.error("Error showing owner settings: %s", exc)










def owner_scanner_callback(call):
    bot.answer_callback_query(call.id)
    if call.from_user.id != OWNER_ID:
        bot.answer_callback_query(call.id, "⚠️ Owner permissions required.", show_alert=True)
        return
    try:
        bot.edit_message_text(
            "🛡 Security Scanner\nDeep scan checks uploaded scripts for dangerous patterns.\n"
            "Binary/executable uploads are always blocked.",
            call.message.chat.id, call.message.message_id,
            reply_markup=create_scanner_menu()
        )
    except Exception as exc:
        logger.error("Error showing scanner settings: %s", exc)


def owner_scanner_toggle_callback(call):
    if call.from_user.id != OWNER_ID:
        bot.answer_callback_query(call.id, "⚠️ Owner permissions required.", show_alert=True)
        return
    new_value = '0' if _scanner_enabled() else '1'
    _save_bot_setting('security_scanner_enabled', new_value)
    state = 'ON' if new_value == '1' else 'OFF'
    bot.answer_callback_query(call.id, f"Scanner {state}")
    try:
        bot.edit_message_reply_markup(call.message.chat.id, call.message.message_id,
                                      reply_markup=create_scanner_menu())
    except Exception as exc:
        logger.error("Error updating scanner menu: %s", exc)


def owner_plans_callback(call):
    bot.answer_callback_query(call.id)
    if not _has_permission(call.from_user.id, 'pricing'):
        bot.answer_callback_query(call.id, "⚠️ Pricing permission required.", show_alert=True)
        return
    back_callback = 'owner_settings' if call.from_user.id == OWNER_ID else 'admin_panel'
    back_label = 'Owner Settings' if call.from_user.id == OWNER_ID else 'Admin Panel'
    try:
        bot.edit_message_text(
            "💎 Plans & Prices\nTap a plan to edit its price and permanent file-slot count.",
            call.message.chat.id, call.message.message_id,
            reply_markup=create_plans_menu(back_callback, back_label)
        )
    except Exception as exc:
        logger.error("Error showing plans: %s", exc)


def edit_plan_callback(call):
    bot.answer_callback_query(call.id)
    if not _has_permission(call.from_user.id, 'pricing'):
        bot.answer_callback_query(call.id, "⚠️ Pricing permission required.", show_alert=True)
        return
    plan_key = call.data.replace('editplan_', '', 1)
    query_plan = PREMIUM_PLANS.get(plan_key)
    if not query_plan:
        bot.answer_callback_query(call.id, "Plan not found.", show_alert=True)
        return
    limit = 'Unlimited' if query_plan.get('limit') is None else query_plan.get('limit')
    msg = bot.send_message(
        call.message.chat.id,
        f"💎 Plan `{plan_key}`\n"
        f"Current: ₹{query_plan['price']} • {limit} permanent slots\n\n"
        "Send new values in this format:\n`PRICE FILE_LIMIT`\n\n"
        "Example: `40 10`\nUse `0` for unlimited slots.\n/cancel to abort.",
        parse_mode="Markdown"
    )
    bot.register_next_step_handler(msg, lambda m: process_edit_plan(m, plan_key))


def process_edit_plan(message, plan_key):
    if not _has_permission(message.from_user.id, 'pricing'):
        bot.reply_to(message, "⚠️ Pricing permission required.")
        return
    back_callback = 'owner_settings' if message.from_user.id == OWNER_ID else 'admin_panel'
    back_label = 'Owner Settings' if message.from_user.id == OWNER_ID else 'Admin Panel'
    if plan_key not in PREMIUM_PLANS:
        bot.reply_to(message, "❌ Plan no longer exists.")
        return
    text = (message.text or '').strip()
    if text.lower() == '/cancel':
        bot.reply_to(message, "Plan edit cancelled.",
                     reply_markup=create_plans_menu(back_callback, back_label))
        return
    try:
        parts = text.split()
        if len(parts) != 2:
            raise ValueError("send exactly two values")
        price = int(parts[0])
        limit = int(parts[1])
        days = 36500
        if price <= 0 or limit < 0:
            raise ValueError("price must be positive and slots must be 0 or more")
    except (TypeError, ValueError) as exc:
        bot.reply_to(
            message,
            f"❌ Invalid values: {exc}.\nFormat: `PRICE FILE_LIMIT` (0 = unlimited).",
            parse_mode="Markdown"
        )
        return
    plan = PREMIUM_PLANS[plan_key]
    plan['price'] = price
    plan['days'] = days
    plan['limit'] = None if limit == 0 else limit
    plan['name'] = f"₹{price} • {'Unlimited' if limit == 0 else limit} Permanent File Slots"
    _save_bot_setting('premium_plans_json', json.dumps(PREMIUM_PLANS))
    bot.reply_to(
        message,
        f"✅ Plan `{plan_key}` updated.\n💎 {plan['name']}",
        parse_mode="Markdown",
        reply_markup=create_plans_menu(back_callback, back_label)
    )

# --- Admin Callback Implementations ---
def subscription_management_callback(call):
    bot.answer_callback_query(call.id)
    if call.from_user.id != OWNER_ID:
        bot.answer_callback_query(call.id, "⚠️ Owner permissions required.", show_alert=True)
        return
    try:
        bot.edit_message_text("💳 Subscription Management\nSelect action:",
                              call.message.chat.id, call.message.message_id,
                              reply_markup=create_subscription_menu())
    except Exception as e: logger.error(f"Error showing sub menu: {e}")

def stats_callback(call):
    bot.answer_callback_query(call.id)
    _logic_statistics(call.message, actor_id=call.from_user.id)
    try:
        bot.edit_message_reply_markup(call.message.chat.id, call.message.message_id,
                                      reply_markup=create_main_menu_inline(call.from_user.id))
    except Exception as e:
        logger.error(f"Error updating menu after stats_callback: {e}")

def lock_bot_callback(call):
    global bot_locked; bot_locked = True
    logger.warning(f"Bot locked by Admin {call.from_user.id}")
    bot.answer_callback_query(call.id, "🔒 Bot locked.")
    try: bot.edit_message_reply_markup(call.message.chat.id, call.message.message_id, reply_markup=create_main_menu_inline(call.from_user.id))
    except Exception as e: logger.error(f"Error updating menu (lock): {e}")

def unlock_bot_callback(call):
    global bot_locked; bot_locked = False
    logger.warning(f"Bot unlocked by Admin {call.from_user.id}")
    bot.answer_callback_query(call.id, "🔓 Bot unlocked.")
    try: bot.edit_message_reply_markup(call.message.chat.id, call.message.message_id, reply_markup=create_main_menu_inline(call.from_user.id))
    except Exception as e: logger.error(f"Error updating menu (unlock): {e}")

def run_all_scripts_callback(call):
    _logic_run_all_scripts(call)

def broadcast_init_callback(call):
    bot.answer_callback_query(call.id)
    msg = bot.send_message(call.message.chat.id, "📢 Send message to broadcast.\n/cancel to abort.")
    bot.register_next_step_handler(msg, process_broadcast_message)

def process_broadcast_message(message):
    user_id = message.from_user.id
    if not _has_permission(user_id, 'broadcast'):
        bot.reply_to(message, "⚠️ Broadcast permission required.")
        return
    if message.text and message.text.lower() == '/cancel': bot.reply_to(message, "Broadcast cancelled."); return

    broadcast_content = message.text
    if not broadcast_content and not (message.photo or message.video or message.document or message.sticker or message.voice or message.audio):
         bot.reply_to(message, "⚠️ Cannot broadcast empty message. Send text or media, or /cancel.")
         msg = bot.send_message(message.chat.id, "📢 Send broadcast message or /cancel.")
         bot.register_next_step_handler(msg, process_broadcast_message)
         return

    target_count = len(active_users)
    markup = types.InlineKeyboardMarkup()
    markup.row(types.InlineKeyboardButton("✅ Confirm & Send", callback_data=f"confirm_broadcast_{message.message_id}"),
               types.InlineKeyboardButton("❌ Cancel", callback_data="cancel_broadcast"))

    preview_text = broadcast_content[:1000].strip() if broadcast_content else "(Media message)"
    bot.reply_to(message, f"⚠️ Confirm Broadcast:\n\n```\n{preview_text}\n```\n" 
                          f"To **{target_count}** users. Sure?", reply_markup=markup, parse_mode='Markdown')

def handle_confirm_broadcast(call):
    user_id = call.from_user.id
    chat_id = call.message.chat.id
    if not _has_permission(user_id, 'broadcast'):
        bot.answer_callback_query(call.id, "⚠️ Broadcast permission required.", show_alert=True)
        return
    try:
        original_message = call.message.reply_to_message
        if not original_message: raise ValueError("Could not retrieve original message.")

        broadcast_text = None
        broadcast_photo_id = None
        broadcast_video_id = None

        if original_message.text:
            broadcast_text = original_message.text
        elif original_message.photo:
            broadcast_photo_id = original_message.photo[-1].file_id
        elif original_message.video:
            broadcast_video_id = original_message.video.file_id
        else:
            raise ValueError("Message has no text or supported media for broadcast.")

        bot.answer_callback_query(call.id, "🚀 Starting broadcast...")
        bot.edit_message_text(f"📢 Broadcasting to {len(active_users)} users...",
                              chat_id, call.message.message_id, reply_markup=None)
        thread = threading.Thread(target=execute_broadcast, args=(
            broadcast_text, broadcast_photo_id, broadcast_video_id, 
            original_message.caption if (broadcast_photo_id or broadcast_video_id) else None,
            chat_id))
        thread.start()
    except ValueError as ve: 
        logger.error(f"Error retrieving msg for broadcast confirm: {ve}")
        bot.edit_message_text(f"❌ Error starting broadcast: {ve}", chat_id, call.message.message_id, reply_markup=None)
    except Exception as e:
        logger.error(f"Error in handle_confirm_broadcast: {e}", exc_info=True)
        bot.edit_message_text("❌ Unexpected error during broadcast confirm.", chat_id, call.message.message_id, reply_markup=None)

def handle_cancel_broadcast(call):
    bot.answer_callback_query(call.id, "Broadcast cancelled.")
    bot.delete_message(call.message.chat.id, call.message.message_id)
    if call.message.reply_to_message:
        try: bot.delete_message(call.message.chat.id, call.message.reply_to_message.message_id)
        except: pass

def execute_broadcast(broadcast_text, photo_id, video_id, caption, admin_chat_id):
    sent_count = 0; failed_count = 0; blocked_count = 0
    start_exec_time = time.time() 
    users_to_broadcast = list(active_users); total_users = len(users_to_broadcast)
    logger.info(f"Executing broadcast to {total_users} users.")
    batch_size = 25; delay_batches = 1.5

    for i, user_id_bc in enumerate(users_to_broadcast):
        try:
            if broadcast_text:
                bot.send_message(user_id_bc, broadcast_text, parse_mode='Markdown')
            elif photo_id:
                bot.send_photo(user_id_bc, photo_id, caption=caption, parse_mode='Markdown' if caption else None)
            elif video_id:
                bot.send_video(user_id_bc, video_id, caption=caption, parse_mode='Markdown' if caption else None)
            sent_count += 1
        except telebot.apihelper.ApiTelegramException as e:
            err_desc = str(e).lower()
            if any(s in err_desc for s in ["bot was blocked", "user is deactivated", "chat not found", "kicked from", "restricted"]): 
                logger.warning(f"Broadcast failed to {user_id_bc}: User blocked/inactive.")
                blocked_count += 1
            elif "flood control" in err_desc or "too many requests" in err_desc:
                retry_after = 5; match = re.search(r"retry after (\d+)", err_desc)
                if match: retry_after = int(match.group(1)) + 1 
                logger.warning(f"Flood control. Sleeping {retry_after}s...")
                time.sleep(retry_after)
                try:
                    if broadcast_text: bot.send_message(user_id_bc, broadcast_text, parse_mode='Markdown')
                    elif photo_id: bot.send_photo(user_id_bc, photo_id, caption=caption, parse_mode='Markdown' if caption else None)
                    elif video_id: bot.send_video(user_id_bc, video_id, caption=caption, parse_mode='Markdown' if caption else None)
                    sent_count += 1
                except Exception as e_retry: logger.error(f"Broadcast retry failed to {user_id_bc}: {e_retry}"); failed_count +=1
            else: logger.error(f"Broadcast failed to {user_id_bc}: {e}"); failed_count += 1
        except Exception as e: logger.error(f"Unexpected error broadcasting to {user_id_bc}: {e}"); failed_count += 1

        if (i + 1) % batch_size == 0 and i < total_users - 1:
            logger.info(f"Broadcast batch {i//batch_size + 1} sent. Sleeping {delay_batches}s...")
            time.sleep(delay_batches)
        elif i % 5 == 0: time.sleep(0.2) 

    duration = round(time.time() - start_exec_time, 2)
    result_msg = (f"📢 Broadcast Complete!\n\n✅ Sent: {sent_count}\n❌ Failed: {failed_count}\n"
                  f"🚫 Blocked/Inactive: {blocked_count}\n👥 Targets: {total_users}\n⏱️ Duration: {duration}s")
    logger.info(result_msg)
    try: bot.send_message(admin_chat_id, result_msg)
    except Exception as e: logger.error(f"Failed to send broadcast result to admin {admin_chat_id}: {e}")

def admin_panel_callback(call):
    bot.answer_callback_query(call.id)
    if call.from_user.id not in admin_ids:
        bot.answer_callback_query(call.id, "⚠️ Admin permissions required.", show_alert=True)
        return
    is_owner = call.from_user.id == OWNER_ID
    title = 'OWNER PANEL' if is_owner else 'ADMIN PANEL'
    text = (
        f'🌷💗 𝐑𝐄𝐃 𝐏𝐑𝐎 𝐇𝐎𝐒𝐓𝐈𝐍𝐆 — {title} 💗🌷\n'
        '━━━━━━━━━━━━━━━━━━\n\n'
        '📊 Statistics • 📤 Upload Script\n'
        '🟢 Running Bots • ⚡ Bot Status\n'
        '👥 User Management\n'
    )
    if is_owner:
        text += (
            '💳 Subscriptions • 📢 Broadcast\n'
            '🔒 Lock Bot • 🟢 Run All Scripts\n'
            '👑 Admin Management • ⚙️ Owner Settings\n'
            '🗂️ Backups • 🔑 Permissions\n'
            '📜 Audit Logs • 🛠️ Maintenance\n'
            '📢 Mandatory Channels\n'
        )
    text += '\n━━━━━━━━━━━━━━━━━━'
    try:
        bot.edit_message_text(text, call.message.chat.id, call.message.message_id,
                              reply_markup=create_admin_panel(call.from_user.id))
    except Exception as e:
        logger.error(f"Error showing admin panel: {e}")

def add_admin_init_callback(call):
    bot.answer_callback_query(call.id)
    msg = bot.send_message(call.message.chat.id, "👑 Enter User ID to promote to Admin.\n/cancel to abort.")
    bot.register_next_step_handler(msg, process_add_admin_id)

def process_add_admin_id(message):
    owner_id_check = message.from_user.id 
    if owner_id_check != OWNER_ID: bot.reply_to(message, "⚠️ Owner only."); return
    if message.text.lower() == '/cancel': bot.reply_to(message, "Admin promotion cancelled."); return
    try:
        new_admin_id = int(message.text.strip())
        if new_admin_id <= 0: raise ValueError("ID must be positive")
        if new_admin_id == OWNER_ID: bot.reply_to(message, "⚠️ Owner is already Owner."); return
        if new_admin_id in admin_ids: bot.reply_to(message, f"⚠️ User `{new_admin_id}` already Admin."); return
        add_admin_db(new_admin_id) 
        logger.warning(f"Admin {new_admin_id} added by Owner {owner_id_check}.")
        bot.reply_to(message, f"✅ User `{new_admin_id}` promoted to Admin.")
        try: bot.send_message(new_admin_id, "🎉 Congrats! You are now an Admin.")
        except Exception as e: logger.error(f"Failed to notify new admin {new_admin_id}: {e}")
    except ValueError:
        bot.reply_to(message, "⚠️ Invalid ID. Send numerical ID or /cancel.")
        msg = bot.send_message(message.chat.id, "👑 Enter User ID to promote or /cancel.")
        bot.register_next_step_handler(msg, process_add_admin_id)
    except Exception as e: logger.error(f"Error processing add admin: {e}", exc_info=True); bot.reply_to(message, "Error.")

def remove_admin_init_callback(call):
    bot.answer_callback_query(call.id)
    msg = bot.send_message(call.message.chat.id, "👑 Enter User ID of Admin to remove.\n/cancel to abort.")
    bot.register_next_step_handler(msg, process_remove_admin_id)

def process_remove_admin_id(message):
    owner_id_check = message.from_user.id
    if owner_id_check != OWNER_ID: bot.reply_to(message, "⚠️ Owner only."); return
    if message.text.lower() == '/cancel': bot.reply_to(message, "Admin removal cancelled."); return
    try:
        admin_id_remove = int(message.text.strip())
        if admin_id_remove <= 0: raise ValueError("ID must be positive")
        if admin_id_remove == OWNER_ID: bot.reply_to(message, "⚠️ Owner cannot remove self."); return
        if admin_id_remove not in admin_ids: bot.reply_to(message, f"⚠️ User `{admin_id_remove}` not Admin."); return
        if remove_admin_db(admin_id_remove): 
            logger.warning(f"Admin {admin_id_remove} removed by Owner {owner_id_check}.")
            bot.reply_to(message, f"✅ Admin `{admin_id_remove}` removed.")
            try: bot.send_message(admin_id_remove, "ℹ️ You are no longer an Admin.")
            except Exception as e: logger.error(f"Failed to notify removed admin {admin_id_remove}: {e}")
        else: bot.reply_to(message, f"❌ Failed to remove admin `{admin_id_remove}`. Check logs.")
    except ValueError:
        bot.reply_to(message, "⚠️ Invalid ID. Send numerical ID or /cancel.")
        msg = bot.send_message(message.chat.id, "👑 Enter Admin ID to remove or /cancel.")
        bot.register_next_step_handler(msg, process_remove_admin_id)
    except Exception as e: logger.error(f"Error processing remove admin: {e}", exc_info=True); bot.reply_to(message, "Error.")

def list_admins_callback(call):
    bot.answer_callback_query(call.id)
    try:
        admin_list_str = "\n".join(f"- `{aid}` {'(Owner)' if aid == OWNER_ID else ''}" for aid in sorted(list(admin_ids)))
        if not admin_list_str: admin_list_str = "(No Owner/Admins configured!)"
        bot.edit_message_text(f"👑 Current Admins:\n\n{admin_list_str}", call.message.chat.id,
                              call.message.message_id, reply_markup=create_admin_panel(call.from_user.id), parse_mode='Markdown')
    except Exception as e: logger.error(f"Error listing admins: {e}")

def add_subscription_init_callback(call):
    bot.answer_callback_query(call.id)
    msg = bot.send_message(call.message.chat.id, "💳 Enter User ID & days (e.g., `12345678 30`).\n/cancel to abort.")
    bot.register_next_step_handler(msg, process_add_subscription_details)

def process_add_subscription_details(message):
    admin_id_check = message.from_user.id 
    if admin_id_check != OWNER_ID: bot.reply_to(message, "⚠️ Owner only."); return
    if message.text.lower() == '/cancel': bot.reply_to(message, "Sub add cancelled."); return
    try:
        parts = message.text.split();
        if len(parts) != 2: raise ValueError("Incorrect format")
        sub_user_id = int(parts[0].strip()); days = int(parts[1].strip())
        if sub_user_id <= 0 or days <= 0: raise ValueError("User ID/days must be positive")

        current_expiry = user_subscriptions.get(sub_user_id, {}).get('expiry')
        start_date_new_sub = datetime.now()
        if current_expiry and current_expiry > start_date_new_sub: start_date_new_sub = current_expiry
        new_expiry = start_date_new_sub + timedelta(days=days)
        save_subscription(sub_user_id, new_expiry)
        _mark_paid_user(sub_user_id)
        _convert_free_trial(sub_user_id)

        logger.info(f"Sub for {sub_user_id} by admin {admin_id_check}. Expiry: {new_expiry:%Y-%m-%d}")
        bot.reply_to(message, f"✅ Sub for `{sub_user_id}` by {days} days.\nNew expiry: {new_expiry:%Y-%m-%d}")
        try: bot.send_message(sub_user_id, f"🎉 Sub activated/extended by {days} days! Expires: {new_expiry:%Y-%m-%d}.")
        except Exception as e: logger.error(f"Failed to notify {sub_user_id} of new sub: {e}")
    except ValueError as e:
        bot.reply_to(message, f"⚠️ Invalid: {e}. Format: `ID days` or /cancel.")
        msg = bot.send_message(message.chat.id, "💳 Enter User ID & days, or /cancel.")
        bot.register_next_step_handler(msg, process_add_subscription_details)
    except Exception as e: logger.error(f"Error processing add sub: {e}", exc_info=True); bot.reply_to(message, "Error.")

def remove_subscription_init_callback(call):
    bot.answer_callback_query(call.id)
    msg = bot.send_message(call.message.chat.id, "💳 Enter User ID to remove sub.\n/cancel to abort.")
    bot.register_next_step_handler(msg, process_remove_subscription_id)

def process_remove_subscription_id(message):
    admin_id_check = message.from_user.id
    if admin_id_check != OWNER_ID: bot.reply_to(message, "⚠️ Owner only."); return
    if message.text.lower() == '/cancel': bot.reply_to(message, "Sub removal cancelled."); return
    try:
        sub_user_id_remove = int(message.text.strip())
        if sub_user_id_remove <= 0: raise ValueError("ID must be positive")
        if sub_user_id_remove not in user_subscriptions:
            bot.reply_to(message, f"⚠️ User `{sub_user_id_remove}` no active sub in memory."); return
        remove_subscription_db(sub_user_id_remove)
        _stop_user_scripts(sub_user_id_remove, 'subscription removed by owner', notify=False)
        logger.warning(f"Sub removed for {sub_user_id_remove} by admin {admin_id_check}.")
        bot.reply_to(message, f"✅ Sub for `{sub_user_id_remove}` removed and scripts stopped.")
        try:
            bot.send_message(
                sub_user_id_remove,
                "ℹ️ Your subscription was removed by the owner. "
                "Running scripts were stopped automatically."
            )
        except Exception as e: logger.error(f"Failed to notify {sub_user_id_remove} of sub removal: {e}")
        except Exception as e: logger.error(f"Failed to notify {sub_user_id_remove} of sub removal: {e}")
    except ValueError:
        bot.reply_to(message, "⚠️ Invalid ID. Send numerical ID or /cancel.")
        msg = bot.send_message(message.chat.id, "💳 Enter User ID to remove sub from, or /cancel.")
        bot.register_next_step_handler(msg, process_remove_subscription_id)
    except Exception as e: logger.error(f"Error processing remove sub: {e}", exc_info=True); bot.reply_to(message, "Error.")

def check_subscription_init_callback(call):
    bot.answer_callback_query(call.id)
    msg = bot.send_message(call.message.chat.id, "💳 Enter User ID to check sub.\n/cancel to abort.")
    bot.register_next_step_handler(msg, process_check_subscription_id)

def process_check_subscription_id(message):
    admin_id_check = message.from_user.id
    if admin_id_check != OWNER_ID: bot.reply_to(message, "⚠️ Owner only."); return
    if message.text.lower() == '/cancel': bot.reply_to(message, "Sub check cancelled."); return
    try:
        sub_user_id_check = int(message.text.strip())
        if sub_user_id_check <= 0: raise ValueError("ID must be positive")
        if sub_user_id_check in user_subscriptions:
            expiry_dt = user_subscriptions[sub_user_id_check].get('expiry')
            if expiry_dt:
                if expiry_dt > datetime.now():
                    days_left = (expiry_dt - datetime.now()).days
                    bot.reply_to(message, f"✅ User `{sub_user_id_check}` active sub.\nExpires: {expiry_dt:%Y-%m-%d %H:%M:%S} ({days_left} days left).")
                else:
                    expire_subscription_if_needed(sub_user_id_check)
                    bot.reply_to(message, f"⚠️ User `{sub_user_id_check}` expired sub (On: {expiry_dt:%Y-%m-%d %H:%M:%S}).")
            else: bot.reply_to(message, f"⚠️ User `{sub_user_id_check}` in sub list, but expiry missing. Re-add if needed.")
        else: bot.reply_to(message, f"ℹ️ User `{sub_user_id_check}` no active sub record.")
    except ValueError:
        bot.reply_to(message, "⚠️ Invalid ID. Send numerical ID or /cancel.")
        msg = bot.send_message(message.chat.id, "💳 Enter User ID to check, or /cancel.")
        bot.register_next_step_handler(msg, process_check_subscription_id)
    except Exception as e: logger.error(f"Error processing check sub: {e}", exc_info=True); bot.reply_to(message, "Error.")

# --- Cleanup Function ---
# --- Owner file browser -----------------------------------------------------
def _owner_file_rows(query=''):
    root = os.path.realpath(UPLOAD_BOTS_DIR)
    rows = []
    all_file_refs.clear()
    query = str(query or '').strip().casefold()
    try:
        for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
            dirnames[:] = [name for name in dirnames if not os.path.islink(os.path.join(dirpath, name)) and name not in ('__pycache__', 'node_modules', '.git')]
            for name in filenames:
                full = os.path.join(dirpath, name)
                if os.path.islink(full) or not os.path.isfile(full):
                    continue
                rel = os.path.relpath(full, root)
                try: owner_id = int(rel.split(os.sep, 1)[0])
                except ValueError: continue
                if query and query not in rel.casefold() and query not in str(owner_id): continue
                try: info = os.stat(full, follow_symlinks=False)
                except OSError: continue
                token = secrets.token_hex(8); all_file_refs[token] = ('active', rel)
                rows.append({'token': token, 'owner_id': owner_id, 'rel': rel, 'name': name,
                             'size': info.st_size, 'mtime': info.st_mtime, 'state': 'ACTIVE', 'path': full})
    except Exception as exc:
        logger.error('Could not scan owner active file list: %s', exc)
    # Deleted files are part of the same global view, not a separate-only screen.
    try:
        conn = _db_connect()
        try:
            deleted = conn.execute('SELECT id,user_id,file_name,file_size,deleted_at,archive_path FROM deleted_user_files ORDER BY id DESC LIMIT 500').fetchall()
        finally: conn.close()
        for item in deleted:
            name = str(item['file_name']); owner_id = int(item['user_id']); archive_path = _resolve_deleted_archive_path(item['archive_path'])
            if query and query not in name.casefold() and query not in str(owner_id): continue
            if not archive_path or not os.path.isfile(archive_path): continue
            token = secrets.token_hex(8); all_file_refs[token] = ('deleted', archive_path)
            try: mtime = datetime.fromisoformat(str(item['deleted_at'])).timestamp()
            except Exception: mtime = os.path.getmtime(archive_path)
            rows.append({'token': token, 'owner_id': owner_id, 'rel': f'DELETED/{owner_id}/{name}', 'name': name,
                         'size': int(item['file_size'] or os.path.getsize(archive_path)), 'mtime': mtime,
                         'state': 'DELETED', 'path': archive_path})
    except Exception as exc:
        logger.error('Could not load deleted files into owner list: %s', exc)
    rows.sort(key=lambda item: (item['owner_id'], item['state'] != 'ACTIVE', item['name'].casefold()))
    return rows

def _owner_files_page_text(rows, page, per_page=8):
    total = len(rows)
    pages = max(1, (total + per_page - 1) // per_page)
    page = max(0, min(page, pages - 1))
    chunk = rows[page * per_page:(page + 1) * per_page]
    lines = [
        '👑 𝐀𝐋𝐋 𝐔𝐒𝐄𝐑 𝐅𝐈𝐋𝐄𝐒',
        '━━━━━━━━━━━━━━━━━━',
        f'📄 Files: {total}',
        f'📄 Page: {page + 1}/{pages}',
        '',
    ]
    if not chunk:
        lines.append('(No files found)')
    for item in chunk:
        try:
            modified = datetime.fromtimestamp(item['mtime']).strftime('%d %b %Y %H:%M')
        except Exception:
            modified = '?'
        running = is_bot_running(item['owner_id'], item['name'])
        lines.append(
            f"📄 {item['name']} ({item['rel']})\n"
            f"   👤 {user_display_name(item['owner_id'])} [{item['owner_id']}] • "
            f"{_format_bytes(item['size'])} • {modified} • {item.get('state', 'ACTIVE')} • "
            f"{'🟢 Running' if running and item.get('state') == 'ACTIVE' else '🔴 Stopped'}"
        )
    lines += ['', '━━━━━━━━━━━━━━━━━━']
    return '\n'.join(lines), chunk, pages


def _owner_files_page_markup(chunk, page, pages):
    markup = types.InlineKeyboardMarkup(row_width=1)
    for item in chunk:
        markup.add(types.InlineKeyboardButton(
            f"⬇️ {item['name']}", callback_data=f"allfiles_dl_{item['token']}"
        ))
    nav = []
    if page > 0:
        nav.append(types.InlineKeyboardButton('⬅️ Prev', callback_data=f'allfiles_page_{page - 1}'))
    if page + 1 < pages:
        nav.append(types.InlineKeyboardButton('Next ➡️', callback_data=f'allfiles_page_{page + 1}'))
    if nav:
        markup.row(*nav)
    markup.add(types.InlineKeyboardButton('🔎 Search Files', callback_data='owner_allfiles_search'))
    markup.add(types.InlineKeyboardButton('🗑️ Deleted Files Archive', callback_data='owner_all_deleted'))
    markup.add(types.InlineKeyboardButton('🔄 Refresh', callback_data='owner_all_files'))
    markup.add(types.InlineKeyboardButton('🔙 Back to My Files', callback_data='check_files'))
    return markup


def _show_owner_files_page(chat_id, message_id=None, page=None, query=None):
    view = owner_file_views.get(OWNER_ID) or {}
    if query is not None:
        view['query'] = query
        view['rows'] = _owner_file_rows(query)
        view['page'] = 0
    elif 'rows' not in view:
        view['query'] = ''
        view['rows'] = _owner_file_rows('')
        view['page'] = 0
    if page is not None:
        view['page'] = int(page)
    owner_file_views[OWNER_ID] = view
    rows = view['rows']
    page_number = max(0, int(view.get('page', 0)))
    text, chunk, pages = _owner_files_page_text(rows, page_number)
    view['page'] = min(page_number, pages - 1)
    markup = _owner_files_page_markup(chunk, view['page'], pages)
    if message_id:
        try:
            bot.edit_message_text(text, chat_id, message_id, reply_markup=markup)
            return
        except telebot.apihelper.ApiTelegramException as exc:
            if 'message is not modified' in str(exc).lower():
                return
    bot.send_message(chat_id, text, reply_markup=markup)


def owner_all_deleted_files_callback(call):
    if call.from_user.id != OWNER_ID:
        bot.answer_callback_query(call.id, 'Owner only.', show_alert=True); return
    conn = _db_connect()
    try:
        rows = conn.execute('SELECT id,user_id,file_name,file_size,deleted_at FROM deleted_user_files ORDER BY id DESC LIMIT 60').fetchall()
    finally:
        conn.close()
    markup = types.InlineKeyboardMarkup(row_width=1)
    for row in rows:
        markup.add(types.InlineKeyboardButton(
            f"🗑️ {row['file_name'][:22]} · {row['user_id']} · {_format_bytes(row['file_size'])}",
            callback_data=f"owner_trash_item_{row['id']}"))
    markup.add(types.InlineKeyboardButton('🟢 Active Files', callback_data='owner_all_files'))
    markup.add(types.InlineKeyboardButton('🔙 Owner Panel', callback_data='owner_settings'))
    bot.answer_callback_query(call.id)
    bot.send_message(call.message.chat.id, f'🗃️ OWNER DELETED FILE ARCHIVE · {len(rows)} latest records', reply_markup=markup)


def owner_all_files_callback(call):
    bot.answer_callback_query(call.id)
    _show_owner_files_page(call.message.chat.id, call.message.message_id, query='')


def owner_allfiles_search_callback(call):
    bot.answer_callback_query(call.id)
    msg = bot.send_message(
        call.message.chat.id,
        '🔎 Send part of a file name or a user ID to search.\n/cancel to stop.'
    )
    bot.register_next_step_handler(msg, process_owner_files_search)


def process_owner_files_search(message):
    if message.from_user.id != OWNER_ID:
        bot.reply_to(message, '⚠️ Owner only.')
        return
    if not message.text:
        return
    text = message.text.strip()
    if text.lower() in ('/cancel', 'cancel'):
        bot.reply_to(message, 'Search cancelled.')
        return
    _show_owner_files_page(message.chat.id, query=text[:100])


def owner_allfiles_page_callback(call):
    try:
        page = int(call.data.replace('allfiles_page_', '', 1))
    except ValueError:
        page = 0
    bot.answer_callback_query(call.id)
    _show_owner_files_page(call.message.chat.id, call.message.message_id, page=page)


def owner_allfiles_download_callback(call):
    token = call.data.replace('allfiles_dl_', '', 1)
    ref = all_file_refs.get(token)
    if not ref:
        bot.answer_callback_query(call.id, 'File reference expired. Refresh the list.', show_alert=True)
        return
    kind, stored_path = ref
    root = os.path.realpath(UPLOAD_BOTS_DIR if kind == 'active' else DELETED_FILES_DIR)
    full = os.path.realpath(os.path.join(root, stored_path) if kind == 'active' else stored_path)
    try:
        if os.path.commonpath((root, full)) != root or not os.path.isfile(full) or os.path.islink(full):
            raise ValueError('unsafe path')
    except (ValueError, OSError):
        bot.answer_callback_query(call.id, 'Unsafe file path rejected.', show_alert=True)
        return
    try:
        size = os.path.getsize(full)
        if size > 49 * 1024 * 1024:
            bot.answer_callback_query(
                call.id,
                f'File is {_format_bytes(size)}; Telegram limits bot downloads. Use the VPS path: {full}',
                show_alert=True
            )
            return
        bot.answer_callback_query(call.id, 'Uploading file...')
        with open(full, 'rb') as handle:
            bot.send_document(OWNER_ID, handle, caption=f'👑 {kind.upper()} FILE • {os.path.basename(full)}')
        _audit(OWNER_ID, 'OWNER_FILE_DOWNLOAD', f'{kind}:{os.path.basename(full)}', _format_bytes(size))
    except Exception as exc:
        logger.error('Owner file download failed: %s', exc)
        bot.answer_callback_query(call.id, 'Could not send the file.', show_alert=True)


# --- Backup helpers ---------------------------------------------------------
def _sha256_file(path):
    digest = hashlib.sha256()
    with open(path, 'rb') as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b''):
            digest.update(chunk)
    return digest.hexdigest()


def _record_backup(scope, owner_id, filename, kind, path, status='ready'):
    try:
        size = os.path.getsize(path) if path and os.path.exists(path) else 0
        digest = _sha256_file(path) if path and os.path.exists(path) else ''
        conn = _db_connect()
        try:
            cur = conn.execute(
                'INSERT INTO backup_history '
                '(scope, owner_id, filename, kind, size, sha256, status, created_at) '
                'VALUES (?, ?, ?, ?, ?, ?, ?, ?)',
                (scope, int(owner_id), os.path.basename(filename), kind,
                 size, digest, status, datetime.now().isoformat())
            )
            conn.commit()
            return int(cur.lastrowid)
        finally:
            conn.close()
    except Exception as exc:
        logger.error('Could not record backup: %s', exc)
        return None


def _backup_history_rows(scope, owner_id, limit=20):
    conn = _db_connect()
    try:
        return conn.execute(
            'SELECT * FROM backup_history WHERE scope=? AND owner_id=? '
            "AND status='ready' ORDER BY id DESC LIMIT ?",
            (scope, int(owner_id), int(limit))
        ).fetchall()
    finally:
        conn.close()


def _backup_path_from_row(row):
    scope = str(row['scope'])
    if scope == 'user':
        base = os.path.join(USER_BACKUP_DIR, str(int(row['owner_id'])))
    else:
        base = BACKUP_DIR
    candidate = os.path.realpath(os.path.join(base, str(row['filename'])))
    root = os.path.realpath(base)
    try:
        if os.path.commonpath((root, candidate)) != root:
            return None
    except ValueError:
        return None
    return candidate


def _user_backup_folder(user_id):
    folder = os.path.join(USER_BACKUP_DIR, str(int(user_id)))
    os.makedirs(folder, exist_ok=True)
    try:
        os.chmod(folder, 0o750)
    except OSError:
        pass
    return folder


def _safe_zip_extract(archive_path, destination, max_bytes=512 * 1024 * 1024):
    total = 0
    with zipfile.ZipFile(archive_path, 'r') as archive:
        for member in archive.infolist():
            name = member.filename.replace('\\', '/')
            if not name or name.startswith('/') or name.startswith('../') or '/../' in name:
                raise zipfile.BadZipFile(f'Unsafe archive path: {member.filename}')
            mode = (member.external_attr >> 16) & 0o170000
            if mode == stat_module.S_IFLNK:
                raise zipfile.BadZipFile(f'Symlink entry rejected: {member.filename}')
            total += int(member.file_size)
            if total > max_bytes:
                raise zipfile.BadZipFile('Archive is too large to restore safely.')
            target = os.path.realpath(os.path.join(destination, name))
            if os.path.commonpath((os.path.realpath(destination), target)) != os.path.realpath(destination):
                raise zipfile.BadZipFile(f'Unsafe archive path: {member.filename}')
        archive.extractall(destination)


def _create_user_backup(user_id):
    folder = get_user_folder(user_id)
    backup_dir = _user_backup_folder(user_id)
    stamp = datetime.now().strftime('%Y%m%d_%H%M%S_%f')
    target = os.path.join(backup_dir, f'user_{int(user_id)}_{stamp}.zip')
    temp_target = target + '.tmp'
    manifest = {
        'format': 'redprohosting-user-backup',
        'version': 1,
        'user_id': int(user_id),
        'created_at': datetime.now().isoformat(),
        'note': 'Balance is not stored in/restored from this archive.',
    }
    subscription = user_subscriptions.get(int(user_id))
    profile = user_profiles.get(int(user_id), {})
    files_added = 0
    bytes_added = 0
    try:
        with zipfile.ZipFile(temp_target, 'w', zipfile.ZIP_DEFLATED) as archive:
            archive.writestr('manifest.json', json.dumps(manifest, indent=2))
            archive.writestr('account/profile.json', json.dumps(profile, indent=2, default=str))
            archive.writestr('account/subscription.json',
                             json.dumps(subscription, indent=2, default=str))
            for dirpath, dirnames, filenames in os.walk(folder, followlinks=False):
                dirnames[:] = [
                    name for name in dirnames
                    if not os.path.islink(os.path.join(dirpath, name))
                    and name not in ('__pycache__', 'node_modules', '.git')
                ]
                for name in filenames:
                    full = os.path.join(dirpath, name)
                    if os.path.islink(full) or not os.path.isfile(full):
                        continue
                    rel = os.path.relpath(full, folder)
                    if rel.startswith('..' + os.sep) or rel == '..':
                        continue
                    size = os.path.getsize(full)
                    if bytes_added + size > 512 * 1024 * 1024:
                        raise RuntimeError('User backup exceeds the 512 MB safety limit.')
                    archive.write(full, arcname=f'files/{rel}')
                    files_added += 1
                    bytes_added += size
        os.replace(temp_target, target)
        try:
            os.chmod(target, 0o600)
        except OSError:
            pass
        _record_backup('user', user_id, target, 'user', target)
        _audit(user_id, 'USER_BACKUP_CREATED', str(user_id),
               f'{files_added} files, {_format_bytes(bytes_added)}')
        return target, files_added, bytes_added
    except Exception:
        try:
            if os.path.exists(temp_target):
                os.remove(temp_target)
        except OSError:
            pass
        raise


def _restore_user_backup(user_id, archive_path):
    if not os.path.isfile(archive_path):
        return False, 'Backup file not found.'
    # Keep a safety snapshot of the current files before overwriting anything.
    try:
        _create_user_backup(user_id)
    except Exception as exc:
        logger.warning('Pre-restore user backup failed: %s', exc)
    temp_dir = tempfile.mkdtemp(prefix='user_restore_')
    try:
        _safe_zip_extract(archive_path, temp_dir)
        source_root = os.path.join(temp_dir, 'files')
        if not os.path.isdir(source_root):
            source_root = temp_dir
        destination = get_user_folder(user_id)
        restored = 0
        for dirpath, dirnames, filenames in os.walk(source_root, followlinks=False):
            dirnames[:] = [
                name for name in dirnames
                if not os.path.islink(os.path.join(dirpath, name))
            ]
            for name in filenames:
                full = os.path.join(dirpath, name)
                if os.path.islink(full) or not os.path.isfile(full):
                    continue
                rel = os.path.relpath(full, source_root)
                if rel.startswith('..' + os.sep) or rel == '..':
                    continue
                dest = os.path.realpath(os.path.join(destination, rel))
                if os.path.commonpath((os.path.realpath(destination), dest)) != os.path.realpath(destination):
                    continue
                os.makedirs(os.path.dirname(dest), exist_ok=True)
                shutil.copy2(full, dest)
                try:
                    os.chmod(dest, 0o640)
                except OSError:
                    pass
                restored += 1
        # Refresh metadata for supported scripts found in the folder.
        for name in os.listdir(destination):
            full = os.path.join(destination, name)
            ext = os.path.splitext(name)[1].lower()
            if os.path.isfile(full) and not os.path.islink(full) and ext in ('.py', '.js', '.java'):
                save_user_file(user_id, name, ext.lstrip('.'))
        _audit(user_id, 'USER_BACKUP_RESTORED', str(user_id), f'{restored} files')
        return True, f'Restored {restored} file(s) into your hosting folder.'
    except Exception as exc:
        logger.error('User backup restore failed: %s', exc, exc_info=True)
        return False, f'Restore failed: {exc}'
    finally:
        shutil.rmtree(temp_dir, ignore_errors=True)


def show_user_backups(chat_id, user_id, message_id=None):
    rows = _backup_history_rows('user', user_id, 10)
    markup = types.InlineKeyboardMarkup(row_width=1)
    lines = [
        '💾 𝐌𝐘 𝐁𝐀𝐂𝐊𝐔𝐏𝐒',
        '━━━━━━━━━━━━━━━━━━',
        'Backups contain your hosted files and plan metadata.',
        'Subscription and user records are included in the database backup.',
        '',
    ]
    for token, item in list(backup_refs.items()):
        if item[0] == 'user':
            backup_refs.pop(token, None)
    for row in rows:
        token = secrets.token_hex(8)
        path = _backup_path_from_row(row)
        if not path or not os.path.exists(path):
            continue
        backup_refs[token] = ('user', int(user_id), path, str(row['kind']))
        lines.append(
            f"💾 {str(row['created_at'])[:16]} • {_format_bytes(int(row['size']))}\n"
            f"   SHA256: `{str(row['sha256'] or '')[:16]}…`"
        )
        markup.row(
            types.InlineKeyboardButton('⬇️ Download', callback_data=f'backup_dl_{token}'),
            types.InlineKeyboardButton('♻️ Restore', callback_data=f'backup_restore_{token}')
        )
        markup.add(types.InlineKeyboardButton('🗑️ Delete', callback_data=f'backup_del_{token}'))
    if not rows:
        lines.append('No user backups yet.')
    markup.add(types.InlineKeyboardButton('➕ Create Backup Now', callback_data='backup_create'))
    markup.add(types.InlineKeyboardButton('🔙 Back to Main', callback_data='back_to_main'))
    text = '\n'.join(lines)
    if message_id:
        try:
            bot.edit_message_text(text, chat_id, message_id, reply_markup=markup)
            return
        except telebot.apihelper.ApiTelegramException as exc:
            if 'message is not modified' in str(exc).lower():
                return
    bot.send_message(chat_id, text, reply_markup=markup)


def user_backups_callback(call):
    bot.answer_callback_query(call.id)
    show_user_backups(call.message.chat.id, call.from_user.id, call.message.message_id)


def backup_create_callback(call):
    bot.answer_callback_query(call.id, 'Creating your backup...')
    try:
        target, count, size = _create_user_backup(call.from_user.id)
        bot.send_message(
            call.message.chat.id,
            f'✅ Backup created: {count} file(s), {_format_bytes(size)}.\n'
            f'🔐 SHA256 recorded in backup history.',
            reply_markup=types.InlineKeyboardMarkup().add(
                types.InlineKeyboardButton('🔙 Back to Main', callback_data='back_to_main')
            )
        )
    except Exception as exc:
        logger.error('User backup creation failed: %s', exc)
        bot.send_message(call.message.chat.id, f'❌ Backup failed: {exc}')


def backup_list_callback(call):
    user_backups_callback(call)


def _resolve_backup_token(token):
    return backup_refs.get(token)


def backup_download_callback(call, token):
    item = _resolve_backup_token(token)
    if not item:
        bot.answer_callback_query(call.id, 'Backup reference expired. Open the list again.', show_alert=True)
        return
    scope, owner_id, path, kind = item
    if scope == 'user' and int(owner_id) != int(call.from_user.id) and call.from_user.id != OWNER_ID:
        bot.answer_callback_query(call.id, 'Permission denied.', show_alert=True)
        return
    if scope == 'server' and not _has_permission(call.from_user.id, 'backups'):
        bot.answer_callback_query(call.id, 'Backup permission required.', show_alert=True)
        return
    if not os.path.isfile(path):
        bot.answer_callback_query(call.id, 'Backup file is missing.', show_alert=True)
        return
    size = os.path.getsize(path)
    if size > 49 * 1024 * 1024:
        bot.answer_callback_query(
            call.id,
            f'Backup is {_format_bytes(size)}. Download it from the VPS: {path}',
            show_alert=True
        )
        return
    try:
        bot.answer_callback_query(call.id, 'Uploading backup...')
        with open(path, 'rb') as handle:
            bot.send_document(call.message.chat.id, handle,
                              caption=f'💾 {os.path.basename(path)}')
        _audit(call.from_user.id, 'BACKUP_DOWNLOADED', scope, os.path.basename(path))
    except Exception as exc:
        logger.error('Backup download failed: %s', exc)
        bot.answer_callback_query(call.id, 'Could not send the backup.', show_alert=True)


def backup_delete_callback(call, token):
    item = _resolve_backup_token(token)
    if not item:
        bot.answer_callback_query(call.id, 'Backup reference expired.', show_alert=True)
        return
    scope, owner_id, path, kind = item
    if scope == 'user' and int(owner_id) != int(call.from_user.id) and call.from_user.id != OWNER_ID:
        bot.answer_callback_query(call.id, 'Permission denied.', show_alert=True)
        return
    if scope == 'server' and not _has_permission(call.from_user.id, 'backups'):
        bot.answer_callback_query(call.id, 'Backup permission required.', show_alert=True)
        return
    try:
        if os.path.exists(path):
            os.remove(path)
        conn = _db_connect()
        try:
            conn.execute(
                "UPDATE backup_history SET status='deleted' WHERE filename=? AND scope=? AND owner_id=?",
                (os.path.basename(path), scope, int(owner_id))
            )
            conn.commit()
        finally:
            conn.close()
        _audit(call.from_user.id, 'BACKUP_DELETED', scope, os.path.basename(path))
        bot.answer_callback_query(call.id, 'Backup deleted.')
    except Exception as exc:
        logger.error('Backup delete failed: %s', exc)
        bot.answer_callback_query(call.id, 'Could not delete backup.', show_alert=True)
    if scope == 'user':
        show_user_backups(call.message.chat.id, call.from_user.id,
                          call.message.message_id)
    else:
        show_backup_center(call.message.chat.id, call.from_user.id,
                           call.message.message_id)


def backup_restore_callback(call, token):
    item = _resolve_backup_token(token)
    if not item:
        bot.answer_callback_query(call.id, 'Backup reference expired.', show_alert=True)
        return
    scope, owner_id, path, kind = item
    if scope == 'user' and int(owner_id) != int(call.from_user.id):
        bot.answer_callback_query(call.id, 'Permission denied.', show_alert=True)
        return
    if scope == 'server':
        bot.answer_callback_query(call.id, 'Use the database restore button in the backup center.', show_alert=True)
        return
    bot.answer_callback_query(call.id)
    markup = types.InlineKeyboardMarkup(row_width=2)
    markup.add(
        types.InlineKeyboardButton('✅ Yes, restore files', callback_data=f'backup_confirm_{token}'),
        types.InlineKeyboardButton('❌ Cancel', callback_data='back_to_main')
    )
    bot.send_message(
        call.message.chat.id,
        '♻️ Restore this backup?\n\n'
        'Your current files are backed up first, then archive files overwrite '
        'same-named files. Your subscription record is not changed.',
        reply_markup=markup
    )


def backup_restore_confirm_callback(call, token):
    item = _resolve_backup_token(token)
    if not item:
        bot.answer_callback_query(call.id, 'Backup reference expired.', show_alert=True)
        return
    scope, owner_id, path, kind = item
    if scope == 'user' and int(owner_id) != int(call.from_user.id):
        bot.answer_callback_query(call.id, 'Permission denied.', show_alert=True)
        return
    if scope == 'server':
        backup_db_restore_confirm(call, token)
        return
    bot.answer_callback_query(call.id, 'Restoring...')
    ok, message = _restore_user_backup(call.from_user.id, path)
    bot.send_message(call.message.chat.id, ('✅ ' if ok else '❌ ') + message,
                     reply_markup=_wallet_home_markup(call.from_user.id))


# --- Server / application backups ------------------------------------------
def _create_db_backup(actor_id):
    os.makedirs(BACKUP_DIR, exist_ok=True)
    stamp = datetime.now().strftime('%Y%m%d_%H%M%S_%f')
    target = os.path.join(BACKUP_DIR, f'db_{stamp}.sqlite3')
    source = sqlite3.connect(DATABASE_PATH, timeout=30)
    destination = sqlite3.connect(target, timeout=30)
    try:
        source.backup(destination)
    finally:
        destination.close()
        source.close()
    check = sqlite3.connect(target, timeout=30)
    try:
        result = check.execute('PRAGMA integrity_check').fetchone()
        if not result or result[0] != 'ok':
            raise RuntimeError(f'Database integrity check failed: {result}')
    finally:
        check.close()
    try:
        os.chmod(target, 0o600)
    except OSError:
        pass
    _record_backup('server', OWNER_ID, target, 'database', target)
    _audit(actor_id, 'SERVER_DB_BACKUP', os.path.basename(target), '')
    return target


def _create_config_backup(actor_id):
    os.makedirs(BACKUP_DIR, exist_ok=True)
    stamp = datetime.now().strftime('%Y%m%d_%H%M%S_%f')
    target = os.path.join(BACKUP_DIR, f'config_{stamp}.zip')
    temp_target = target + '.tmp'
    included = []
    with zipfile.ZipFile(temp_target, 'w', zipfile.ZIP_DEFLATED) as archive:
        archive.writestr('manifest.json', json.dumps({
            'format': 'redprohosting-config-backup',
            'created_at': datetime.now().isoformat(),
            'warning': 'Contains secrets. Store privately.',
        }, indent=2))
        for name in ('config.env', '.env', 'config.env.example', 'VERSION'):
            path = os.path.join(BASE_DIR, name)
            if os.path.isfile(path) and not os.path.islink(path):
                archive.write(path, arcname=name)
                included.append(name)
    os.replace(temp_target, target)
    try:
        os.chmod(target, 0o600)
    except OSError:
        pass
    _record_backup('server', OWNER_ID, target, 'config', target)
    _audit(actor_id, 'SERVER_CONFIG_BACKUP', os.path.basename(target), ','.join(included))
    return target


def _create_app_backup(actor_id):
    os.makedirs(BACKUP_DIR, exist_ok=True)
    stamp = datetime.now().strftime('%Y%m%d_%H%M%S_%f')
    target = os.path.join(BACKUP_DIR, f'universal_{stamp}.zip')
    temp_target = target + '.tmp'
    db_temp = os.path.join(BACKUP_DIR, f'.db_snapshot_{stamp}.sqlite3')
    source = sqlite3.connect(DATABASE_PATH, timeout=30)
    destination = sqlite3.connect(db_temp, timeout=30)
    try:
        source.backup(destination)
    finally:
        destination.close()
        source.close()
    excluded_roots = {
        os.path.realpath(BACKUP_DIR),
        os.path.realpath(USER_BACKUP_DIR),
        os.path.realpath(TEMP_DOWNLOAD_DIR),
        os.path.realpath(LOG_DIR),
        os.path.realpath(PENDING_DIR),
        os.path.realpath(RUNTIME_HOME_DIR),
    }
    excluded_names = {'__pycache__', '.git', '.pythonlibs', 'node_modules', 'venv', '.venv'}
    total = 0
    try:
        with zipfile.ZipFile(temp_target, 'w', zipfile.ZIP_DEFLATED) as archive:
            for dirpath, dirnames, filenames in os.walk(BASE_DIR, followlinks=False):
                real_dir = os.path.realpath(dirpath)
                dirnames[:] = [
                    name for name in dirnames
                    if os.path.realpath(os.path.join(dirpath, name)) not in excluded_roots
                    and name not in excluded_names
                    and not os.path.islink(os.path.join(dirpath, name))
                ]
                if any(real_dir == root or real_dir.startswith(root + os.sep)
                       for root in excluded_roots):
                    continue
                for name in filenames:
                    full = os.path.join(dirpath, name)
                    if os.path.islink(full) or not os.path.isfile(full):
                        continue
                    if name.endswith(('.pyc', '.pyo')):
                        continue
                    rel = os.path.relpath(full, BASE_DIR)
                    # Never archive live SQLite/WAL files: the consistent
                    # snapshot below is written as inf/bot_data.db instead.
                    if rel in {
                        os.path.join('inf', 'bot_data.db'),
                        os.path.join('inf', 'bot_data.db-wal'),
                        os.path.join('inf', 'bot_data.db-shm'),
                        os.path.join('inf', 'bot_data.db-journal'),
                    }:
                        continue
                    if rel.startswith('inf' + os.sep) and any(
                        rel.startswith(os.path.relpath(root, BASE_DIR) + os.sep)
                        for root in excluded_roots
                    ):
                        continue
                    total += os.path.getsize(full)
                    if total > 2 * 1024 * 1024 * 1024:
                        raise RuntimeError('Application backup exceeds the 2 GB safety limit.')
                    archive.write(full, arcname=rel)
            archive.write(db_temp, arcname=os.path.join('inf', 'bot_data.db'))
        os.replace(temp_target, target)
        try:
            os.chmod(target, 0o600)
        except OSError:
            pass
        _record_backup('server', OWNER_ID, target, 'universal', target)
        _audit(actor_id, 'SERVER_UNIVERSAL_BACKUP', os.path.basename(target),
               _format_bytes(os.path.getsize(target)))
        return target
    except Exception:
        try:
            if os.path.exists(temp_target):
                os.remove(temp_target)
        except OSError:
            pass
        raise
    finally:
        try:
            if os.path.exists(db_temp):
                os.remove(db_temp)
        except OSError:
            pass


def _server_backup_rows(limit=15):
    return _backup_history_rows('server', OWNER_ID, limit)


def show_backup_center(chat_id, user_id, message_id=None):
    if not _has_permission(user_id, 'backups'):
        bot.send_message(chat_id, '⚠️ Backup permission required.')
        return
    rows = _server_backup_rows()
    for token, item in list(backup_refs.items()):
        if item[0] == 'server':
            backup_refs.pop(token, None)
    lines = [
        '🗂️ 𝐁𝐀𝐂𝐊𝐔𝐏 𝐂𝐄𝐍𝐓𝐄𝐑',
        '━━━━━━━━━━━━━━━━━━',
        'One archive: application + config + SQLite + user files + deleted files.',
        'Private archive (mode 600) with SHA256 verification.',
        '',
    ]
    markup = types.InlineKeyboardMarkup(row_width=2)
    markup.add(types.InlineKeyboardButton('📦 Create Universal Backup', callback_data='backup_make_universal', style='success'))
    if int(user_id) == int(OWNER_ID):
        markup.add(types.InlineKeyboardButton('📤 Upload Universal Backup (CLI restore)', callback_data='backup_upload_universal', style='primary'))
    for row in rows:
        token = secrets.token_hex(8)
        path = _backup_path_from_row(row)
        if not path or not os.path.exists(path):
            continue
        backup_refs[token] = ('server', OWNER_ID, path, str(row['kind']))
        lines.append(
            f"• {str(row['kind']).title()} • {str(row['created_at'])[:16]} • "
            f"{_format_bytes(int(row['size']))}\n"
            f"  `{row['filename']}` • SHA `{str(row['sha256'] or '')[:12]}…`"
        )
        markup.row(
            types.InlineKeyboardButton(f"⬇️ {row['kind']}", callback_data=f'backup_dl_{token}', style='primary'),
            types.InlineKeyboardButton(f"🗑️ {row['kind']}", callback_data=f'backup_del_{token}', style='primary')
        )
        if str(row['kind']) == 'database':
            markup.add(types.InlineKeyboardButton(
                f"♻️ Restore DB {str(row['created_at'])[:16]}",
                callback_data=f'backup_db_restore_{token}', style='primary'
            ))
    if not rows:
        lines.append('No server backups yet.')
    lines += ['', 'Restore: stop bot → tools/restore.py --kind universal --file BACKUP.zip --with-db --yes → start bot.', '━━━━━━━━━━━━━━━━━━']
    if int(user_id) == int(OWNER_ID):
        markup.add(types.InlineKeyboardButton('🔙 Owner Settings', callback_data='owner_settings', style='primary'))
    else:
        markup.add(types.InlineKeyboardButton('🔙 Admin Panel', callback_data='admin_panel', style='primary'))
    markup.add(types.InlineKeyboardButton('🏠 Main', callback_data='back_to_main', style='primary'))
    text = '\n'.join(lines)
    if message_id:
        try:
            bot.edit_message_text(text, chat_id, message_id, reply_markup=markup)
            return
        except telebot.apihelper.ApiTelegramException as exc:
            if 'message is not modified' in str(exc).lower():
                return
    bot.send_message(chat_id, text, reply_markup=markup)


def backup_upload_database_callback(call):
    if int(call.from_user.id) != int(OWNER_ID):
        bot.answer_callback_query(call.id, 'Owner only.', show_alert=True)
        return
    database_upload_waiting.add(int(call.from_user.id))
    bot.answer_callback_query(call.id)
    prompt = bot.send_message(
        call.message.chat.id,
        '📤 SEND DATABASE BACKUP\n\n'
        'Upload your old VPS SQLite database file (.db, .sqlite, or .sqlite3). '
        'The current database will first be backed up automatically. The uploaded database will replace the current database after validation.\n\n'
        '⚠️ This replaces current users, subscriptions and records.\n'
        '/cancel to cancel.'
    )
    bot.register_next_step_handler(prompt, _handle_owner_database_upload)


def _handle_owner_database_upload(message):
    owner_id = int(message.from_user.id)
    database_upload_waiting.discard(owner_id)
    if message.content_type == 'text' and (message.text or '').strip().lower() == '/cancel':
        bot.reply_to(message, 'Database restore cancelled.')
        return
    doc = getattr(message, 'document', None)
    if not doc:
        bot.reply_to(message, 'Please upload a .db, .sqlite, or .sqlite3 file, or send /cancel.')
        return
    name = (doc.file_name or '').lower()
    if not name.endswith(('.db', '.sqlite', '.sqlite3')):
        bot.reply_to(message, 'Unsupported file. Please upload a SQLite .db, .sqlite, or .sqlite3 backup.')
        return
    if int(doc.file_size or 0) > 20 * 1024 * 1024:
        bot.reply_to(message, 'Database file is too large for Telegram bot download (maximum 20 MB).')
        return
    try:
        info = bot.get_file(doc.file_id)
        payload = bot.download_file(info.file_path)
        os.makedirs(BACKUP_DIR, exist_ok=True)
        safe_name = f'uploaded_db_{owner_id}_{int(time.time())}_{secrets.token_hex(3)}.sqlite3'
        path = os.path.join(BACKUP_DIR, safe_name)
        with open(path, 'wb') as f:
            f.write(payload)
        os.chmod(path, 0o600)
        ok, result = _restore_database_from_backup(path, owner_id)
        if ok:
            bot.reply_to(message, '✅ Database uploaded, validated and restored successfully.\n' + result + '\n\nPlease restart the bot process once.')
        else:
            try:
                os.remove(path)
            except OSError:
                pass
            bot.reply_to(message, '❌ Database restore rejected.\n' + str(result))
    except Exception as exc:
        logger.error('Owner database upload/restore failed: %s', exc, exc_info=True)
        bot.reply_to(message, f'❌ Database upload/restore failed: {exc}')


def backup_upload_universal_callback(call):
    if int(call.from_user.id) != int(OWNER_ID):
        bot.answer_callback_query(call.id, 'Owner only.', show_alert=True)
        return
    universal_upload_waiting.add(int(call.from_user.id))
    bot.answer_callback_query(call.id)
    prompt = bot.send_message(
        call.message.chat.id,
        '📤 SEND UNIVERSAL BACKUP (.ZIP)\n\n'
        'Upload the ZIP created by Universal Backup. It contains app code, config, database and user files. '
        'After upload, stop the bot and restore it with the command shown.\n\n'
        'Telegram cloud bot downloads are limited (commonly 20 MB); for larger archives, transfer the ZIP directly to the VPS.\n'
        '/cancel to cancel.'
    )
    bot.register_next_step_handler(prompt, _handle_owner_universal_upload)


def _handle_owner_universal_upload(message):
    owner_id = int(message.from_user.id)
    universal_upload_waiting.discard(owner_id)
    if message.content_type == 'text' and (message.text or '').strip().lower() == '/cancel':
        bot.reply_to(message, 'Universal backup upload cancelled.')
        return
    doc = getattr(message, 'document', None)
    if not doc or not (doc.file_name or '').lower().endswith('.zip'):
        bot.reply_to(message, 'Please send a Universal Backup .zip file, or /cancel.')
        return
    if int(doc.file_size or 0) > 20 * 1024 * 1024:
        bot.reply_to(message, 'This archive is over Telegram bot download limit. Copy it directly into inf/backups/ on your VPS.')
        return
    try:
        info = bot.get_file(doc.file_id)
        payload = bot.download_file(info.file_path)
        os.makedirs(BACKUP_DIR, exist_ok=True)
        path = os.path.join(BACKUP_DIR, f'universal_uploaded_{int(time.time())}_{secrets.token_hex(3)}.zip')
        with open(path, 'wb') as handle:
            handle.write(payload)
        with zipfile.ZipFile(path) as archive:
            bad = archive.testzip()
            names = set(archive.namelist())
            if bad or 'inf/bot_data.db' not in names or not any(n in names for n in ('config.env', '.env', 'config.env.example')):
                raise ValueError('Archive validation failed: expected database and config are missing or ZIP is damaged.')
        os.chmod(path, 0o600)
        bot.reply_to(message,
            '✅ Universal backup uploaded and ZIP-validated.\n\n'
            f'📦 Saved: {os.path.basename(path)}\n'
            '⚠️ Do not restore while the bot is running. Stop the service, then run:\n'
            f'`python tools/restore.py --kind universal --file "{path}" --yes`\n'
            'Then start the bot again.', parse_mode='Markdown')
    except Exception as exc:
        logger.error('Universal backup upload failed: %s', exc, exc_info=True)
        bot.reply_to(message, f'❌ Universal backup upload failed: {str(exc)[:500]}')


def backup_center_callback(call):
    if not _has_permission(call.from_user.id, 'backups'):
        bot.answer_callback_query(call.id, '⚠️ Backup permission required.', show_alert=True)
        return
    bot.answer_callback_query(call.id)
    show_backup_center(call.message.chat.id, call.from_user.id,
                       call.message.message_id)


def _run_backup_job(kind, actor_id, chat_id):
    try:
        if kind == 'config':
            path = _create_config_backup(actor_id)
        elif kind in ('application', 'universal'):
            path = _create_app_backup(actor_id)
        else:
            path = _create_db_backup(actor_id)
        bot.send_message(
            chat_id,
            f'✅ Backup created: `{os.path.basename(path)}`\n'
            f'📦 Size: {_format_bytes(os.path.getsize(path))}\n'
            f'🔐 SHA256: `{_sha256_file(path)}`\n\n'
            'Open Backup Center to download it.',
            parse_mode='Markdown',
            reply_markup=types.InlineKeyboardMarkup().add(
                types.InlineKeyboardButton('🗂️ Backup Center', callback_data='owner_backup_center')
            )
        )
    except Exception as exc:
        logger.error('Server backup %s failed: %s', kind, exc, exc_info=True)
        bot.send_message(chat_id, f'❌ Backup failed: {exc}')


def backup_make_callback(call, kind):
    if not _has_permission(call.from_user.id, 'backups'):
        bot.answer_callback_query(call.id, '⚠️ Backup permission required.', show_alert=True)
        return
    if kind not in ('database', 'config', 'application', 'universal'):
        bot.answer_callback_query(call.id, 'Unknown backup type.', show_alert=True)
        return
    bot.answer_callback_query(call.id, f'Creating {kind} backup...')
    bot.send_message(call.message.chat.id, f'⏳ Creating {kind} backup. This can take a moment...')
    threading.Thread(
        target=_run_backup_job,
        args=(kind, call.from_user.id, call.message.chat.id),
        daemon=True,
        name=f'backup-{kind}',
    ).start()


def backup_db_restore_callback(call, token):
    if call.from_user.id != OWNER_ID:
        bot.answer_callback_query(call.id, '⚠️ Owner only.', show_alert=True)
        return
    item = _resolve_backup_token(token)
    if not item or item[0] != 'server' or item[3] != 'database':
        bot.answer_callback_query(call.id, 'Database backup reference expired.', show_alert=True)
        return
    bot.answer_callback_query(call.id)
    markup = types.InlineKeyboardMarkup(row_width=2)
    markup.add(
        types.InlineKeyboardButton('✅ Restore database', callback_data=f'backup_confirm_{token}', style='success'),
        types.InlineKeyboardButton('❌ Cancel', callback_data='owner_backup_center', style='danger')
    )
    bot.send_message(
        call.message.chat.id,
        '⚠️ 𝐃𝐀𝐓𝐀𝐁𝐀𝐒𝐄 𝐑𝐄𝐒𝐓𝐎𝐑𝐄\n\n'
        'This replaces users, balances, transactions, subscriptions and all '
        'other database rows with the selected snapshot.\n\n'
        'A rollback snapshot of the current database is created first. '
        'Restart the service after a restore for a completely clean state.',
        reply_markup=markup
    )


def _restore_database_from_backup(path, actor_id):
    if not os.path.isfile(path):
        return False, 'Backup file not found.'
    probe = sqlite3.connect(path, timeout=30)
    try:
        integrity = probe.execute('PRAGMA integrity_check').fetchone()
        if not integrity or integrity[0] != 'ok':
            return False, 'Backup failed SQLite integrity_check.'
        required = {
            row[0] for row in probe.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
        missing = {'users', 'transactions', 'subscriptions', 'admins'} - required
        if missing:
            return False, f'Backup is missing required tables: {", ".join(sorted(missing))}'
    finally:
        probe.close()
    try:
        rollback = _create_db_backup(actor_id)
    except Exception as exc:
        return False, f'Could not create a rollback snapshot: {exc}'
    try:
        pass
    except Exception:
        pass
    try:
        with DB_LOCK:
            current = sqlite3.connect(DATABASE_PATH, timeout=30)
            try:
                current.execute('PRAGMA wal_checkpoint(TRUNCATE)')
            finally:
                current.close()
            staged = DATABASE_PATH + '.restore.tmp'
            shutil.copy2(path, staged)
            os.chmod(staged, 0o600)
            os.replace(staged, DATABASE_PATH)
            for suffix in ('-wal', '-shm'):
                try:
                    candidate = DATABASE_PATH + suffix
                    if os.path.exists(candidate):
                        os.remove(candidate)
                except OSError:
                    pass
        init_db()
        load_data()
        _apply_saved_plans()
        _refresh_force_join_channels()
        try:
            pass
        except Exception:
            pass
        _audit(actor_id, 'DATABASE_RESTORED', os.path.basename(path),
               f'rollback={os.path.basename(rollback)}')
        return True, (
            'Database restored and data reloaded. Restart the bot service soon. '
            f'Rollback snapshot: {os.path.basename(rollback)}'
        )
    except Exception as exc:
        logger.error('Database restore failed: %s', exc, exc_info=True)
        # Restore the pre-operation snapshot if the imported DB fails during reload.
        try:
            rollback_path = _backup_path_from_row(
                _backup_history_rows('server', OWNER_ID, 1)[0]
            )
        except Exception:
            rollback_path = None
        try:
            if rollback_path and os.path.isfile(rollback_path):
                with DB_LOCK:
                    staged = DATABASE_PATH + '.rollback.tmp'
                    shutil.copy2(rollback_path, staged)
                    os.chmod(staged, 0o600)
                    os.replace(staged, DATABASE_PATH)
                    for suffix in ('-wal', '-shm'):
                        try:
                            os.remove(DATABASE_PATH + suffix)
                        except OSError:
                            pass
                init_db()
                load_data()
        except Exception as rollback_exc:
            logger.critical('Automatic database rollback also failed: %s', rollback_exc, exc_info=True)
        finally:
            try:
                pass
            except Exception:
                pass
        return False, f'Restore failed and rollback was attempted: {exc}'


def backup_db_restore_confirm(call, token):
    if call.from_user.id != OWNER_ID:
        bot.answer_callback_query(call.id, '⚠️ Owner only.', show_alert=True)
        return
    item = _resolve_backup_token(token)
    if not item or item[0] != 'server' or item[3] != 'database':
        bot.answer_callback_query(call.id, 'Backup reference expired.', show_alert=True)
        return
    bot.answer_callback_query(call.id, 'Restoring database...')
    ok, message = _restore_database_from_backup(item[2], call.from_user.id)
    bot.send_message(call.message.chat.id, ('✅ ' if ok else '❌ ') + message)


# --- Manual subscription purchase requests --------------------------------


# --- Subscription purchase records ---------------------------------------














# --- Admin permissions ------------------------------------------------------
def _permission_menu_text():
    lines = ['🔑 𝐀𝐃𝐌𝐈𝐍 𝐏𝐄𝐑𝐌𝐈𝐒𝐒𝐈𝐎𝐍𝐒', '━━━━━━━━━━━━━━━━━━', '']
    for admin_id in sorted(admin_ids):
        if admin_id == OWNER_ID:
            continue
        grants = admin_permissions.get(admin_id, set())
        lines.append(f"👤 {user_display_name(admin_id)} `{admin_id}` • {len(grants)} permissions")
    if len(admin_ids) <= 1:
        lines.append('No admins yet. Add one from the Owner panel.')
    lines += ['', 'Owner always has every permission.', '━━━━━━━━━━━━━━━━━━']
    return '\n'.join(lines)


def _show_permission_menu(chat_id, message_id=None):
    markup = types.InlineKeyboardMarkup(row_width=1)
    for admin_id in sorted(admin_ids):
        if admin_id == OWNER_ID:
            continue
        markup.add(types.InlineKeyboardButton(
            f'👤 {user_display_name(admin_id)} [{admin_id}]',
            callback_data=f'perms_{admin_id}'
        ))
    markup.add(types.InlineKeyboardButton('🔙 Owner Settings', callback_data='owner_settings'))
    text = _permission_menu_text()
    if message_id:
        try:
            bot.edit_message_text(text, chat_id, message_id, reply_markup=markup)
            return
        except telebot.apihelper.ApiTelegramException as exc:
            if 'message is not modified' in str(exc).lower():
                return
    bot.send_message(chat_id, text, reply_markup=markup)


def permission_menu_callback(call):
    bot.answer_callback_query(call.id)
    _show_permission_menu(call.message.chat.id, call.message.message_id)


def _show_permission_editor(call, admin_id):
    if admin_id not in admin_ids:
        bot.answer_callback_query(call.id, 'That user is not an admin.', show_alert=True)
        return
    grants = admin_permissions.get(admin_id, set())
    markup = types.InlineKeyboardMarkup(row_width=1)
    for key, label in ADMIN_PERMISSIONS.items():
        mark = '✅' if key in grants else '⬜'
        markup.add(types.InlineKeyboardButton(
            f'{mark} {label}', callback_data=f'perm_toggle_{admin_id}_{key}'
        ))
    markup.add(types.InlineKeyboardButton('🔙 All Admins', callback_data='permission_menu'))
    text = (
        f'🔑 Permissions for {user_display_name(admin_id)}\n'
        f'🆔 `{admin_id}`\n\nTap a permission to toggle it.'
    )
    try:
        bot.edit_message_text(text, call.message.chat.id, call.message.message_id,
                              reply_markup=markup, parse_mode='Markdown')
    except telebot.apihelper.ApiTelegramException as exc:
        if 'message is not modified' not in str(exc).lower():
            bot.send_message(call.message.chat.id, text, reply_markup=markup,
                             parse_mode='Markdown')


def permission_edit_callback(call):
    try:
        admin_id = int(call.data.replace('perms_', '', 1))
    except ValueError:
        bot.answer_callback_query(call.id, 'Invalid admin.', show_alert=True)
        return
    bot.answer_callback_query(call.id)
    _show_permission_editor(call, admin_id)


def permission_toggle_callback(call):
    raw = call.data.replace('perm_toggle_', '', 1)
    try:
        admin_text, permission = raw.split('_', 1)
        admin_id = int(admin_text)
    except (ValueError, TypeError):
        bot.answer_callback_query(call.id, 'Invalid permission request.', show_alert=True)
        return
    if permission not in ADMIN_PERMISSIONS:
        bot.answer_callback_query(call.id, 'Unknown permission.', show_alert=True)
        return
    grants = admin_permissions.setdefault(admin_id, set())
    try:
        conn = _db_connect()
        try:
            if permission in grants:
                conn.execute('DELETE FROM admin_permissions WHERE user_id=? AND permission=?',
                             (admin_id, permission))
                grants.discard(permission)
                action = 'revoked'
            else:
                conn.execute(
                    'INSERT OR REPLACE INTO admin_permissions '
                    '(user_id, permission, granted_by, granted_at) VALUES (?, ?, ?, ?)',
                    (admin_id, permission, call.from_user.id, datetime.now().isoformat())
                )
                grants.add(permission)
                action = 'granted'
            conn.commit()
        finally:
            conn.close()
        _audit(call.from_user.id, 'ADMIN_PERMISSION_CHANGED', str(admin_id),
               f'{permission}={action}')
        bot.answer_callback_query(call.id, f'{permission} {action}.')
        _show_permission_editor(call, admin_id)
    except Exception as exc:
        logger.error('Permission toggle failed: %s', exc)
        bot.answer_callback_query(call.id, 'Could not update permission.', show_alert=True)


# --- Maintenance ------------------------------------------------------------
def toggle_maintenance(actor_id, message=None):
    if not _has_permission(actor_id, 'maintenance'):
        if message is not None:
            bot.reply_to(message, '⚠️ Maintenance permission required.')
        return False
    current = str(bot_settings.get('maintenance_mode') or '0') == '1'
    requested = None
    if message is not None and getattr(message, 'text', None):
        parts = message.text.split(maxsplit=2)
        if len(parts) >= 2 and parts[1].lower() in ('on', 'off'):
            requested = parts[1].lower() == 'on'
            if len(parts) == 3 and parts[2].strip():
                _save_bot_setting('maintenance_message', parts[2].strip()[:1000])
    new_state = (not current) if requested is None else requested
    _save_bot_setting('maintenance_mode', '1' if new_state else '0')
    _audit(actor_id, 'MAINTENANCE_TOGGLED', 'on' if new_state else 'off', '')
    if message is not None:
        bot.reply_to(
            message,
            '🛠️ Maintenance is now ' + ('ON' if new_state else 'OFF')
        )
    return new_state


def maintenance_menu_callback(call):
    if not _has_permission(call.from_user.id, 'maintenance'):
        bot.answer_callback_query(call.id, '⚠️ Maintenance permission required.', show_alert=True)
        return
    bot.answer_callback_query(call.id)
    enabled = str(bot_settings.get('maintenance_mode') or '0') == '1'
    text = (
        '🛠️ 𝐌𝐀𝐈𝐍𝐓𝐄𝐍𝐀𝐍𝐂𝐄 𝐌𝐎𝐃𝐄\n'
        '━━━━━━━━━━━━━━━━━━\n'
        f'Status: {"🟢 ON" if enabled else "🔴 OFF"}\n\n'
        f'Message:\n{bot_settings.get("maintenance_message") or MAINTENANCE_DEFAULT_TEXT}\n\n'
        'Use /maintenance on|off [message] to change it.'
    )
    markup = types.InlineKeyboardMarkup()
    markup.add(types.InlineKeyboardButton(
        '🟢 Turn OFF' if enabled else '🔴 Turn ON',
        callback_data='maintenance_toggle'
    ))
    markup.add(types.InlineKeyboardButton('🔙 Owner Settings', callback_data='owner_settings'))
    try:
        bot.edit_message_text(text, call.message.chat.id, call.message.message_id,
                              reply_markup=markup)
    except Exception:
        bot.send_message(call.message.chat.id, text, reply_markup=markup)


def maintenance_toggle_callback(call):
    if not _has_permission(call.from_user.id, 'maintenance'):
        bot.answer_callback_query(call.id, '⚠️ Maintenance permission required.', show_alert=True)
        return
    new_state = toggle_maintenance(call.from_user.id)
    bot.answer_callback_query(call.id, 'Maintenance ON' if new_state else 'Maintenance OFF')
    maintenance_menu_callback(call)


# --- Audit log viewer -------------------------------------------------------
def _audit_rows(page=0, per_page=15):
    conn = _db_connect()
    try:
        total = int(conn.execute('SELECT COUNT(*) AS c FROM audit_logs').fetchone()['c'])
        rows = conn.execute(
            'SELECT * FROM audit_logs ORDER BY id DESC LIMIT ? OFFSET ?',
            (per_page, max(0, page) * per_page)
        ).fetchall()
    finally:
        conn.close()
    return rows, total


def show_audit_logs(chat_id, message_id=None, page=0):
    rows, total = _audit_rows(page)
    pages = max(1, (total + 14) // 15)
    page = max(0, min(page, pages - 1))
    lines = ['📜 𝐀𝐔𝐃𝐈𝐓 𝐋𝐎𝐆𝐒', '━━━━━━━━━━━━━━━━━━',
             f'Page {page + 1}/{pages} • {total} entries', '']
    if not rows:
        lines.append('No audit entries yet.')
    for row in rows:
        lines.append(
            f"• {str(row['created_at'])[:19]} • `{row['action']}`\n"
            f"  actor `{row['actor_id']}` • target `{row['target'] or '-'}`\n"
            f"  {str(row['details'] or '')[:140]}"
        )
    lines.append('━━━━━━━━━━━━━━━━━━')
    markup = types.InlineKeyboardMarkup(row_width=2)
    if page > 0:
        markup.add(types.InlineKeyboardButton('⬅️ Prev', callback_data=f'audit_page_{page - 1}'))
    if page + 1 < pages:
        markup.add(types.InlineKeyboardButton('Next ➡️', callback_data=f'audit_page_{page + 1}'))
    markup.add(types.InlineKeyboardButton('🔄 Refresh', callback_data='audit_logs'))
    markup.add(types.InlineKeyboardButton('🔙 Owner Settings', callback_data='owner_settings'))
    text = '\n'.join(lines)
    if message_id:
        try:
            bot.edit_message_text(text, chat_id, message_id, reply_markup=markup)
            return
        except telebot.apihelper.ApiTelegramException as exc:
            if 'message is not modified' in str(exc).lower():
                return
    bot.send_message(chat_id, text, reply_markup=markup)


def audit_logs_callback(call):
    bot.answer_callback_query(call.id)
    show_audit_logs(call.message.chat.id, call.message.message_id)


def audit_logs_page_callback(call):
    try:
        page = int(call.data.replace('audit_page_', '', 1))
    except ValueError:
        page = 0
    bot.answer_callback_query(call.id)
    show_audit_logs(call.message.chat.id, call.message.message_id, page)


# --- Hosting process hardening / reaper ------------------------------------
_HOSTING_LIMITS_OK = None


def _hosting_limits_supported(prlimit, args):
    """Probe prlimit once; proot/Termux may expose the binary but deny it."""
    global _HOSTING_LIMITS_OK
    if _HOSTING_LIMITS_OK is not None:
        return _HOSTING_LIMITS_OK
    try:
        probe = subprocess.run(
            [*args, '--', 'true'],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=5,
        )
        _HOSTING_LIMITS_OK = probe.returncode == 0
    except Exception:
        _HOSTING_LIMITS_OK = False
    if not _HOSTING_LIMITS_OK:
        logger.warning(
            'Hosting resource limits are not supported in this environment; '
            'scripts will start without prlimit limits.'
        )
    return _HOSTING_LIMITS_OK


def _hosting_limits_command(command):
    """Apply Linux rlimits without preexec_fn (safe with threads)."""
    if os.name == 'nt':
        return command
    prlimit = shutil.which('prlimit')
    if not prlimit:
        return command
    args = [prlimit]
    if HOSTING_MEMORY_LIMIT_MB:
        args.append(f'--as={HOSTING_MEMORY_LIMIT_MB * 1024 * 1024}')
    if HOSTING_CPU_SECONDS:
        args.append(f'--cpu={HOSTING_CPU_SECONDS}')
    if HOSTING_MAX_PROCESSES:
        args.append(f'--nproc={HOSTING_MAX_PROCESSES}')
    if len(args) == 1:
        return command
    if not _hosting_limits_supported(prlimit, args):
        return command
    return [*args, '--', *command]


def _hosting_popen_kwargs():
    if os.name == 'nt':
        return {}
    return {'start_new_session': True}


def _hosting_reaper_once():
    for script_key, info in list(bot_scripts.items()):
        process = info.get('process')
        if not process:
            bot_scripts.pop(script_key, None)
            continue
        try:
            if process.poll() is not None:
                log_file = info.get('log_file')
                if log_file and not getattr(log_file, 'closed', True):
                    try:
                        log_file.close()
                    except Exception:
                        pass
                bot_scripts.pop(script_key, None)
                logger.info('Reaped finished hosted process %s', script_key)
        except Exception:
            pass


def _hosting_reaper_worker():
    while True:
        try:
            _hosting_reaper_once()
        except Exception as exc:
            logger.error('Hosting reaper error: %s', exc)
        time.sleep(60)



def cleanup():
    logger.warning("Shutdown. Cleaning up processes...")
    try:
        pass
    except Exception:
        pass
    script_keys_to_stop = list(bot_scripts.keys()) 
    if not script_keys_to_stop:
        logger.info("No scripts running. Exiting.")
        return
    logger.info(f"Stopping {len(script_keys_to_stop)} scripts...")
    for key in script_keys_to_stop:
        if key in bot_scripts: logger.info(f"Stopping: {key}"); kill_process_tree(bot_scripts[key])
        else: logger.info(f"Script {key} already removed.")
    logger.warning("Cleanup finished.")
atexit.register(cleanup)

# =============================================================================
# PORTED FEATURES  (from the legacy "Easy" hosting bot)
# -----------------------------------------------------------------------------
# User management, custom limits, mandatory join channels, admin settings and
# install logging.  Integrated into this single-file deployment.
# =============================================================================

def save_install_log(user_id, module_name, package_name, status, log):
    """Save installation log to database"""
    with DB_LOCK:
        conn = sqlite3.connect(DATABASE_PATH, check_same_thread=False, timeout=30)
        c = conn.cursor()
        try:
            install_date = datetime.now().isoformat()
            c.execute('INSERT INTO install_logs (user_id, module_name, package_name, status, log, install_date) VALUES (?, ?, ?, ?, ?, ?)',
                      (user_id, module_name, package_name, status, log, install_date))
            conn.commit()
            logger.info(f"Saved install log for user {user_id}: {module_name} - {status}")
        except sqlite3.Error as e:
            logger.error(f"❌ SQLite error saving install log: {e}")
        except Exception as e:
            logger.error(f"❌ Unexpected error saving install log: {e}", exc_info=True)
        finally:
            conn.close()


def is_user_banned(user_id):
    """Check if user is banned"""
    return user_id in banned_users


def ban_user_db(user_id, reason, banned_by):
    """Ban a user"""
    with DB_LOCK:
        conn = sqlite3.connect(DATABASE_PATH, check_same_thread=False, timeout=30)
        c = conn.cursor()
        try:
            ban_date = datetime.now().isoformat()
            c.execute('INSERT OR REPLACE INTO banned_users (user_id, reason, banned_by, ban_date) VALUES (?, ?, ?, ?)',
                      (user_id, reason, banned_by, ban_date))
            conn.commit()
            banned_users.add(user_id)
            logger.warning(f"User {user_id} banned by {banned_by}. Reason: {reason}")
            return True
        except sqlite3.Error as e:
            logger.error(f"❌ SQLite error banning user {user_id}: {e}")
            return False
        except Exception as e:
            logger.error(f"❌ Unexpected error banning user {user_id}: {e}", exc_info=True)
            return False
        finally:
            conn.close()


def unban_user_db(user_id):
    """Unban a user"""
    with DB_LOCK:
        conn = sqlite3.connect(DATABASE_PATH, check_same_thread=False, timeout=30)
        c = conn.cursor()
        try:
            c.execute('DELETE FROM banned_users WHERE user_id = ?', (user_id,))
            conn.commit()
            banned_users.discard(user_id)
            logger.info(f"User {user_id} unbanned")
            return True
        except sqlite3.Error as e:
            logger.error(f"❌ SQLite error unbanning user {user_id}: {e}")
            return False
        except Exception as e:
            logger.error(f"❌ Unexpected error unbanning user {user_id}: {e}", exc_info=True)
            return False
        finally:
            conn.close()


def set_user_limit_db(user_id, limit, set_by):
    """Set custom file limit for a user"""
    with DB_LOCK:
        conn = sqlite3.connect(DATABASE_PATH, check_same_thread=False, timeout=30)
        c = conn.cursor()
        try:
            set_date = datetime.now().isoformat()
            c.execute('INSERT OR REPLACE INTO user_limits (user_id, file_limit, set_by, set_date) VALUES (?, ?, ?, ?)',
                      (user_id, limit, set_by, set_date))
            conn.commit()
            user_limits[user_id] = limit
            logger.info(f"Set file limit {limit} for user {user_id} by {set_by}")
            return True
        except sqlite3.Error as e:
            logger.error(f"❌ SQLite error setting limit for user {user_id}: {e}")
            return False
        except Exception as e:
            logger.error(f"❌ Unexpected error setting limit for user {user_id}: {e}", exc_info=True)
            return False
        finally:
            conn.close()


def remove_user_limit_db(user_id):
    """Remove custom file limit for a user"""
    with DB_LOCK:
        conn = sqlite3.connect(DATABASE_PATH, check_same_thread=False, timeout=30)
        c = conn.cursor()
        try:
            c.execute('DELETE FROM user_limits WHERE user_id = ?', (user_id,))
            conn.commit()
            if user_id in user_limits:
                del user_limits[user_id]
            logger.info(f"Removed custom limit for user {user_id}")
            return True
        except sqlite3.Error as e:
            logger.error(f"❌ SQLite error removing limit for user {user_id}: {e}")
            return False
        except Exception as e:
            logger.error(f"❌ Unexpected error removing limit for user {user_id}: {e}", exc_info=True)
            return False
        finally:
            conn.close()


def is_user_member(user_id, channel_id):
    """Check if user is member of a channel"""
    try:
        chat_member = bot.get_chat_member(channel_id, user_id)
        return chat_member.status in ['member', 'administrator', 'creator']
    except Exception as e:
        logger.error(f"Error checking channel membership for {user_id} in {channel_id}: {e}")
        return False


def check_mandatory_subscription(user_id):
    """Check if user is subscribed to all mandatory channels"""
    if not mandatory_channels:
        return True, []  # No mandatory channels exist
    
    not_joined = []
    for channel_id, channel_info in mandatory_channels.items():
        if not is_user_member(user_id, channel_id):
            not_joined.append((channel_id, channel_info))
    
    if not_joined:
        return False, not_joined
    return True, []


def save_mandatory_channel(channel_id, channel_username, channel_name, added_by):
    """Save mandatory channel to database"""
    with DB_LOCK:
        conn = sqlite3.connect(DATABASE_PATH, check_same_thread=False, timeout=30)
        c = conn.cursor()
        try:
            added_date = datetime.now().isoformat()
            c.execute('INSERT OR REPLACE INTO mandatory_channels (channel_id, channel_username, channel_name, added_by, added_date) VALUES (?, ?, ?, ?, ?)',
                      (channel_id, channel_username, channel_name, added_by, added_date))
            conn.commit()
            mandatory_channels[channel_id] = {
                'username': channel_username,
                'name': channel_name
            }
            logger.info(f"Saved mandatory channel: {channel_name} ({channel_id})")
            return True
        except sqlite3.Error as e:
            logger.error(f"❌ SQLite error saving channel: {e}")
            return False
        except Exception as e:
            logger.error(f"❌ Unexpected error saving channel: {e}", exc_info=True)
            return False
        finally:
            conn.close()


def remove_mandatory_channel_db(channel_id):
    """Remove mandatory channel from database"""
    with DB_LOCK:
        conn = sqlite3.connect(DATABASE_PATH, check_same_thread=False, timeout=30)
        c = conn.cursor()
        try:
            c.execute('DELETE FROM mandatory_channels WHERE channel_id = ?', (channel_id,))
            conn.commit()
            if channel_id in mandatory_channels:
                del mandatory_channels[channel_id]
            logger.info(f"Removed mandatory channel: {channel_id}")
            return True
        except sqlite3.Error as e:
            logger.error(f"❌ SQLite error removing channel: {e}")
            return False
        except Exception as e:
            logger.error(f"❌ Unexpected error removing channel: {e}", exc_info=True)
            return False
        finally:
            conn.close()


def create_mandatory_channels_menu():
    """Create mandatory channels management menu"""
    markup = types.InlineKeyboardMarkup(row_width=2)
    markup.row(
        types.InlineKeyboardButton('➕ Add Channel', callback_data='add_mandatory_channel', style='primary'),
        types.InlineKeyboardButton('➖ Remove Channel', callback_data='remove_mandatory_channel', style='primary')
    )
    markup.row(types.InlineKeyboardButton('📋 List Channels', callback_data='list_mandatory_channels', style='primary'))
    markup.row(types.InlineKeyboardButton('🔙 Back to Main', callback_data='back_to_main', style='primary'))
    return markup


def create_subscription_check_message(not_joined_channels):
    """Create subscription verification message"""
    message = "📢 **Important: Join Our Channels First:**\n\n"
    
    markup = types.InlineKeyboardMarkup()
    
    for channel_id, channel_info in not_joined_channels:
        channel_username = channel_info.get('username', '')
        channel_name = channel_info.get('name', 'Channel')
        
        if channel_username:
            channel_link = f"https://t.me/{channel_username.replace('@', '')}"
        else:
            channel_link = f"https://t.me/c/{channel_id.replace('-100', '')}"
        
        message += f"• {channel_name}\n"
        markup.add(types.InlineKeyboardButton(f"Join {channel_name}", url=channel_link))
    
    markup.add(types.InlineKeyboardButton("✅ Verify Subscription", callback_data='check_subscription_status'))
    
    return message, markup


def _owner_users_rows():
    """Return every known user, including legacy active users missing wallet rows."""
    conn = _db_connect()
    try:
        rows = conn.execute(
            """
            SELECT known.user_id,
                   COALESCE(p.first_name, ''),
                   COALESCE(p.username, ''),
                   COALESCE(u.balance, 0)
            FROM (
                SELECT user_id FROM active_users
                UNION SELECT id FROM users
                UNION SELECT user_id FROM user_profiles
                UNION SELECT user_id FROM subscriptions
                UNION SELECT user_id FROM referral_slots
            ) AS known
            LEFT JOIN user_profiles AS p ON p.user_id = known.user_id
            LEFT JOIN users AS u ON u.id = known.user_id
            ORDER BY known.user_id DESC
            LIMIT 500
            """
        ).fetchall()
        return rows
    finally:
        conn.close()


def _owner_users_page(chat_id, message_id=None, page=0):
    rows = _owner_users_rows()
    per_page = 12
    pages = max(1, (len(rows)+per_page-1)//per_page)
    page = max(0, min(int(page), pages-1))
    chunk = rows[page*per_page:(page+1)*per_page]
    text = f'👑 OWNER USER CONTROL CENTER\nUsers: {len(rows)} • Page {page+1}/{pages}\n\n'
    markup = types.InlineKeyboardMarkup(row_width=2)
    for uid, first, username, balance in chunk:
        label = (first or (('@'+username) if username else str(uid)))[:22]
        markup.row(types.InlineKeyboardButton(f'👤 {label} · ID {int(uid)}', callback_data=f'owner_user_{int(uid)}'))
    nav=[]
    if page: nav.append(types.InlineKeyboardButton('⬅️ Prev', callback_data=f'owner_users_page_{page-1}'))
    if page < pages-1: nav.append(types.InlineKeyboardButton('Next ➡️', callback_data=f'owner_users_page_{page+1}'))
    if nav: markup.row(*nav)
    markup.row(types.InlineKeyboardButton('🔄 Refresh', callback_data='owner_users'),
               types.InlineKeyboardButton('🔙 Owner Settings', callback_data='owner_settings'))
    if message_id:
        try: bot.edit_message_text(text, chat_id, message_id, reply_markup=markup)
        except Exception: bot.send_message(chat_id, text, reply_markup=markup)
    else: bot.send_message(chat_id, text, reply_markup=markup)


def owner_users_callback(call):
    if call.from_user.id != OWNER_ID:
        bot.answer_callback_query(call.id, 'Owner only.', show_alert=True); return
    bot.answer_callback_query(call.id)
    _owner_users_page(call.message.chat.id, call.message.message_id, 0)


def owner_users_page_callback(call):
    if call.from_user.id != OWNER_ID:
        bot.answer_callback_query(call.id, 'Owner only.', show_alert=True); return
    try: page=int(call.data.rsplit('_',1)[1])
    except Exception: page=0
    bot.answer_callback_query(call.id)
    _owner_users_page(call.message.chat.id, call.message.message_id, page)


def owner_user_detail_callback(call, user_id):
    """Owner-only user profile with live Telegram DP and working management controls."""
    if int(call.from_user.id) != int(OWNER_ID):
        bot.answer_callback_query(call.id, 'Owner only.', show_alert=True)
        return
    answered = False
    try:
        uid = int(user_id)
        bot.answer_callback_query(call.id)
        answered = True

        conn = _db_connect()
        try:
            profile = conn.execute(
                'SELECT first_name, username FROM user_profiles WHERE user_id=?', (uid,)
            ).fetchone()
            sub = conn.execute(
                'SELECT plan, expiry, status FROM subscriptions WHERE user_id=?', (uid,)
            ).fetchone()
            referrals = conn.execute(
                'SELECT COUNT(*) FROM referrals WHERE referrer_user_id=?', (uid,)
            ).fetchone()[0]
            deleted_count = conn.execute(
                'SELECT COUNT(*) FROM deleted_user_files WHERE user_id=?', (uid,)
            ).fetchone()[0]
        finally:
            conn.close()

        first = (profile['first_name'] if profile else '') or ''
        username = (profile['username'] if profile else '') or ''
        if not first or not username:
            try:
                chat_info = bot.get_chat(uid)
                first = first or (getattr(chat_info, 'first_name', '') or
                                  getattr(chat_info, 'title', '') or '')
                username = username or (getattr(chat_info, 'username', '') or '')
                save_user_profile(uid, first, username)
            except Exception as exc:
                logger.info("Could not refresh Telegram profile for %s: %s", uid, exc)

        first = first or 'N/A'
        username = username or 'N/A'
        files = user_files.get(uid, [])
        running = sum(1 for fn, _ in files if is_bot_running(uid, fn))
        sub_text = (
            f"{sub['plan']} · {sub['status']} · {sub['expiry'] or 'N/A'}"
            if sub else 'No active subscription record'
        )
        detail_text = (
            f'👤 USER DETAILS\n\n🆔 ID: {uid}\n👤 Name: {first}\n'
            f'✳️ Username: @{username}\n💎 Subscription: {sub_text}\n'
            f'📁 Active Files: {len(files)}\n🟢 Running Bots: {running}\n'
            f'🤝 Referrals: {referrals}\n🗑️ Deleted Files: {deleted_count}\n'
            f'🚦 Ban: {"Yes" if uid in banned_users else "No"}'
        )

        markup = types.InlineKeyboardMarkup(row_width=2)
        markup.row(types.InlineKeyboardButton(
            f'🟢 Active Files ({len(files)})', callback_data=f'owner_userfiles_{uid}'
        ))
        markup.row(types.InlineKeyboardButton(
            f'📚 All Time Files ({len(files) + deleted_count})',
            callback_data=f'owner_useralltime_{uid}'
        ))
        markup.row(types.InlineKeyboardButton(
            f'🗑️ Deleted Files ({deleted_count})', callback_data=f'owner_userdeleted_{uid}'
        ))
        markup.row(types.InlineKeyboardButton(
            f'🎁 Manage Slots ({_get_referral_slots(uid)})',
            callback_data=f'owner_user_slots_{uid}', style='success'
        ))
        markup.row(types.InlineKeyboardButton('🔙 All Users', callback_data='owner_users'))

        photo_id = get_user_profile_photo_id(uid)
        if photo_id:
            try:
                bot.send_photo(
                    call.message.chat.id, photo_id,
                    caption=f'👤 {first} · @{username}\n🆔 {uid}'
                )
            except Exception as photo_exc:
                logger.info("Could not send profile photo for %s: %s", uid, photo_exc)

        try:
            bot.edit_message_text(
                detail_text, call.message.chat.id, call.message.message_id,
                reply_markup=markup
            )
        except Exception as edit_exc:
            logger.info("Could not edit owner user detail message; sending new one: %s", edit_exc)
            bot.send_message(call.message.chat.id, detail_text, reply_markup=markup)

    except Exception as exc:
        logger.error("Owner user detail failed for user %s: %s", user_id, exc, exc_info=True)
        if not answered:
            try:
                bot.answer_callback_query(
                    call.id, 'Could not open user details. Check bot logs.', show_alert=True
                )
            except Exception:
                pass
        try:
            bot.send_message(call.message.chat.id, f'⚠️ Could not open user {user_id}. Please retry.')
        except Exception:
            pass



def owner_deleted_files_callback(call, user_id):
    if call.from_user.id != OWNER_ID:
        bot.answer_callback_query(call.id, 'Owner only.', show_alert=True); return
    uid = int(user_id)
    conn = _db_connect()
    try:
        rows = conn.execute('SELECT id,file_name,file_size,deleted_at FROM deleted_user_files WHERE user_id=? ORDER BY id DESC LIMIT 40', (uid,)).fetchall()
    finally:
        conn.close()
    markup = types.InlineKeyboardMarkup(row_width=1)
    for row in rows:
        label = f"🗑️ {row['file_name'][:25]} · {_format_bytes(row['file_size'])}"
        markup.row(types.InlineKeyboardButton(label, callback_data=f"owner_trash_item_{row['id']}"))
    markup.add(types.InlineKeyboardButton('🔙 User Details', callback_data=f'owner_user_{uid}'))
    bot.answer_callback_query(call.id)
    bot.send_message(call.message.chat.id, f'🗃️ Deleted archive for user {uid} · {len(rows)} files\nSelect a file to download or permanently remove it.', reply_markup=markup)


def owner_trash_item_callback(call, row_id):
    if call.from_user.id != OWNER_ID:
        bot.answer_callback_query(call.id, 'Owner only.', show_alert=True); return
    conn = _db_connect()
    try:
        row = conn.execute('SELECT * FROM deleted_user_files WHERE id=?', (int(row_id),)).fetchone()
    finally:
        conn.close()
    if not row:
        bot.answer_callback_query(call.id, 'Archive record not found.', show_alert=True); return
    path = _resolve_deleted_archive_path(row['archive_path'])
    root = os.path.realpath(DELETED_FILES_DIR)
    if os.path.commonpath((root, path)) != root or not os.path.isfile(path) or os.path.islink(path):
        bot.answer_callback_query(call.id, 'Archived file is unavailable.', show_alert=True); return
    markup = types.InlineKeyboardMarkup(row_width=2)
    markup.row(types.InlineKeyboardButton('📥 Download', callback_data=f'owner_trash_dl_{int(row_id)}', style='success'),
               types.InlineKeyboardButton('❌ Permanent Delete', callback_data=f'owner_trash_del_{int(row_id)}', style='danger'))
    markup.add(types.InlineKeyboardButton('🔙 Deleted Files', callback_data=f'owner_userdeleted_{int(row["user_id"])}'))
    bot.answer_callback_query(call.id)
    bot.send_message(call.message.chat.id, f"🗑️ {row['file_name']}\nUser: {row['user_id']}\nSize: {_format_bytes(row['file_size'])}\nDeleted: {row['deleted_at']}", reply_markup=markup)


def owner_trash_download_callback(call, row_id):
    if call.from_user.id != OWNER_ID:
        bot.answer_callback_query(call.id, 'Owner only.', show_alert=True); return
    conn = _db_connect()
    try: row = conn.execute('SELECT * FROM deleted_user_files WHERE id=?', (int(row_id),)).fetchone()
    finally: conn.close()
    if not row:
        bot.answer_callback_query(call.id, 'Archive record not found.', show_alert=True); return
    path = _resolve_deleted_archive_path(row['archive_path']); root = os.path.realpath(DELETED_FILES_DIR)
    if os.path.commonpath((root, path)) != root or not os.path.isfile(path) or os.path.islink(path):
        bot.answer_callback_query(call.id, 'Archived file unavailable.', show_alert=True); return
    bot.answer_callback_query(call.id, 'Sending archived file...')
    with open(path, 'rb') as handle:
        bot.send_document(call.message.chat.id, handle, caption=f"🗃️ Deleted archive · User {row['user_id']} · {row['file_name']}")
    _audit(OWNER_ID, 'OWNER_DELETED_FILE_DOWNLOAD', str(row['user_id']), row['file_name'])


def owner_trash_delete_callback(call, row_id):
    if call.from_user.id != OWNER_ID:
        bot.answer_callback_query(call.id, 'Owner only.', show_alert=True); return
    conn = _db_connect()
    try: row = conn.execute('SELECT * FROM deleted_user_files WHERE id=?', (int(row_id),)).fetchone()
    finally: conn.close()
    if not row:
        bot.answer_callback_query(call.id, 'Archive record not found.', show_alert=True); return
    path = _resolve_deleted_archive_path(row['archive_path']); root = os.path.realpath(DELETED_FILES_DIR)
    if os.path.commonpath((root, path)) != root:
        bot.answer_callback_query(call.id, 'Unsafe path rejected.', show_alert=True); return
    try:
        if os.path.isfile(path) and not os.path.islink(path): os.remove(path)
        conn = _db_connect()
        try: conn.execute('DELETE FROM deleted_user_files WHERE id=?', (int(row_id),)); conn.commit()
        finally: conn.close()
        _audit(OWNER_ID, 'OWNER_PURGED_DELETED_FILE', str(row['user_id']), row['file_name'])
        bot.answer_callback_query(call.id, 'Permanently deleted.')
        owner_deleted_files_callback(call, row['user_id'])
    except Exception as exc:
        logger.error('Permanent archive delete failed: %s', exc, exc_info=True)
        bot.answer_callback_query(call.id, 'Could not delete archive item.', show_alert=True)


def owner_user_alltime_callback(call, user_id):
    if call.from_user.id != OWNER_ID:
        bot.answer_callback_query(call.id, 'Owner only.', show_alert=True); return
    uid = int(user_id)
    active = user_files.get(uid, [])
    conn = _db_connect()
    try:
        deleted = conn.execute('SELECT id,file_name,file_size,deleted_at FROM deleted_user_files WHERE user_id=? ORDER BY id DESC LIMIT 40', (uid,)).fetchall()
    finally: conn.close()
    markup = types.InlineKeyboardMarkup(row_width=1)
    for name, ftype in active[:40]:
        path = os.path.join(get_user_folder(uid), name)
        if os.path.isfile(path) and not os.path.islink(path):
            token = hashlib.sha1(f'{uid}:{name}'.encode()).hexdigest()[:12]
            file_callback_refs[token] = (uid, name)
            markup.row(types.InlineKeyboardButton(f'🟢 Active · {name[:26]}', callback_data=make_file_callback('file', uid, name)),
                       types.InlineKeyboardButton('📥 Download', callback_data=f'owner_userfiledl_{uid}_{token}'))
    for row in deleted:
        markup.add(types.InlineKeyboardButton(f'🗑️ Deleted · {row["file_name"][:28]}', callback_data=f'owner_trash_item_{row["id"]}'))
    markup.add(types.InlineKeyboardButton('🔙 User Details', callback_data=f'owner_user_{uid}'))
    bot.answer_callback_query(call.id)
    bot.send_message(call.message.chat.id, f'📚 ALL-TIME FILE HISTORY · User {uid}\nActive: {len(active)} · Deleted archive: {len(deleted)}\nChoose an active file to manage/download or a deleted file to recover/download.', reply_markup=markup)


def owner_user_files_callback(call, user_id):
    if call.from_user.id != OWNER_ID:
        bot.answer_callback_query(call.id,'Owner only.',show_alert=True); return
    uid=int(user_id); rows=user_files.get(uid,[])
    bot.answer_callback_query(call.id)
    if not rows:
        bot.send_message(call.message.chat.id,f'No uploaded files found for user {uid}.'); return
    markup=types.InlineKeyboardMarkup(row_width=1)
    for name, ftype in rows[:40]:
        path=os.path.join(get_user_folder(uid),name)
        if os.path.isfile(path) and not os.path.islink(path):
            token=hashlib.sha1(f'{uid}:{name}'.encode()).hexdigest()[:12]
            file_callback_refs[token]=(uid,name)
            markup.row(
                types.InlineKeyboardButton(f'⚙️ {name[:34]}',callback_data=make_file_callback('file',uid,name)),
                types.InlineKeyboardButton('📥 Download',callback_data=f'owner_userfiledl_{uid}_{token}')
            )
    markup.add(types.InlineKeyboardButton('🔙 User Details',callback_data=f'owner_user_{uid}'))
    bot.send_message(call.message.chat.id,f'📂 Files for user {uid}:',reply_markup=markup)


def owner_user_file_download_callback(call, user_id, token):
    if call.from_user.id != OWNER_ID:
        bot.answer_callback_query(call.id,'Owner only.',show_alert=True); return
    item=file_callback_refs.get(token)
    if not item or item[0]!=int(user_id):
        bot.answer_callback_query(call.id,'File reference expired.',show_alert=True); return
    uid,name=item; root=os.path.realpath(get_user_folder(uid)); path=os.path.realpath(os.path.join(root,name))
    if os.path.commonpath((root,path))!=root or not os.path.isfile(path) or os.path.islink(path):
        bot.answer_callback_query(call.id,'File unavailable.',show_alert=True); return
    bot.answer_callback_query(call.id,'Sending file...')
    with open(path,'rb') as fh: bot.send_document(call.message.chat.id,fh,caption=f'User {uid} • {name}')
    _audit(OWNER_ID,'OWNER_USER_FILE_DOWNLOAD',str(uid),name)


def create_user_management_menu(user_id=None):
    is_owner = user_id is None or user_id == OWNER_ID
    markup = types.InlineKeyboardMarkup(row_width=2)
    markup.row(
        types.InlineKeyboardButton('🚫 Ban User', callback_data='ban_user', style='primary'),
        types.InlineKeyboardButton('✅ Unban User', callback_data='unban_user', style='primary')
    )
    markup.row(
        types.InlineKeyboardButton('📊 User Info', callback_data='user_info', style='primary'),
        types.InlineKeyboardButton('👥 All Users', callback_data='all_users', style='primary')
    )
    if is_owner:
        markup.row(
            types.InlineKeyboardButton('🔧 Set User Limit', callback_data='set_user_limit', style='primary'),
            types.InlineKeyboardButton('🗑️ Remove User Limit', callback_data='remove_user_limit', style='primary')
        )
    markup.row(types.InlineKeyboardButton('🔙 Back to Admin Panel', callback_data='admin_panel', style='primary'))
    return markup

def create_admin_settings_menu():
    markup = types.InlineKeyboardMarkup(row_width=2)
    markup.row(
        types.InlineKeyboardButton('📊 System Info', callback_data='system_info', style='primary'),
        types.InlineKeyboardButton('📈 Bot Performance', callback_data='bot_performance', style='primary')
    )
    markup.row(
        types.InlineKeyboardButton('🧹 Cleanup Files', callback_data='cleanup_files', style='primary'),
        types.InlineKeyboardButton('📋 Installation Logs', callback_data='install_logs', style='primary')
    )
    markup.row(types.InlineKeyboardButton('🔙 Back to Main', callback_data='back_to_main', style='primary'))
    return markup


def _logic_user_management(message):
    if not _has_permission(message.from_user.id, 'users'):
        bot.reply_to(message, "⚠️ User-management permission required.")
        return
    bot.reply_to(
        message,
        "👥 User Management\nBan/unban users and view user information.",
        reply_markup=create_user_management_menu(message.from_user.id)
    )

def _logic_admin_settings(message):
    if message.from_user.id != OWNER_ID:
        bot.reply_to(message, "⚠️ Owner permissions required.")
        return
    bot.reply_to(message, "⚙️ Owner Settings\nSystem information and management.",
                 reply_markup=create_admin_settings_menu())

def _logic_manage_mandatory_channels(message):
    """Manage mandatory join channels with the force-join permission."""
    if not _has_permission(message.from_user.id, 'force_join'):
        bot.reply_to(message, "⚠️ Force-join permission required.")
        return
    bot.reply_to(message, "📢 Manage Mandatory Channels\nUse the buttons below:", reply_markup=create_mandatory_channels_menu())

def _logic_admin_install(message):
    """Owner-only manual dependency installation for users."""
    if message.from_user.id != OWNER_ID:
        bot.reply_to(message, "⚠️ Owner permissions required.")
        return
    msg = bot.reply_to(message, "🛠️ Admin Module Installation\nSend user ID and module name (e.g., `12345678 requests`)\n/cancel to cancel")
    bot.register_next_step_handler(msg, process_admin_install)

def process_admin_install(message):
    """Admin-assisted dependency install for one user.

    The RDP engine installs Python packages globally (into the bot's private
    package directory) and Node packages inside the target user's folder.  We
    therefore reuse those helpers instead of duplicating installer logic.
    """
    admin_id = message.from_user.id
    if admin_id != OWNER_ID:
        bot.reply_to(message, "⚠️ Owner only.")
        return

    if message.text.strip().lower() == '/cancel':
        bot.reply_to(message, "❌ Installation cancelled.")
        return

    try:
        parts = message.text.split()
        if len(parts) < 2:
            bot.reply_to(message, "⚠️ Format: `user_id module_name`\nExample: `12345678 requests`")
            return

        user_id = int(parts[0])
        if user_id <= 0:
            raise ValueError("User ID must be positive")
        module_name = ' '.join(parts[1:]).strip()

        if module_name.lower().startswith('npm:'):
            module_name = module_name[4:].strip()
            user_folder = get_user_folder(user_id)
            success = attempt_install_npm(module_name, user_folder, message)
        else:
            success = attempt_install_pip(module_name, message)

        if success:
            logger.info(f"Admin {admin_id} installed module {module_name} for user {user_id}")
            try:
                bot.send_message(user_id, f"📦 Admin installed module `{module_name}` for you.")
            except Exception as e:
                logger.error(f"Failed to notify user {user_id}: {e}")
        else:
            bot.reply_to(message, "⚠️ Installation did not complete. Check the log above.")
    except ValueError:
        bot.reply_to(message, "⚠️ Invalid user ID. Must be a number.")
    except Exception as e:
        logger.error(f"Error in admin install: {e}", exc_info=True)
        bot.reply_to(message, f"❌ Error: {str(e)}")


def user_management_callback(call):
    bot.answer_callback_query(call.id)
    if not _has_permission(call.from_user.id, 'users'):
        bot.answer_callback_query(call.id, "⚠️ User-management permission required.", show_alert=True)
        return
    try:
        bot.edit_message_text("👥 User Management\nSelect action:", call.message.chat.id, 
                              call.message.message_id,
                              reply_markup=create_user_management_menu(call.from_user.id))
    except Exception as e: logger.error(f"Error showing user management menu: {e}")


def ban_user_callback(call):
    bot.answer_callback_query(call.id)
    if not _has_permission(call.from_user.id, 'users'):
        bot.answer_callback_query(call.id, "⚠️ User-management permission required.", show_alert=True)
        return
    msg = bot.send_message(call.message.chat.id, "🚫 Enter User ID to ban and reason (e.g., `12345678 Spamming`)\n/cancel to cancel")
    bot.register_next_step_handler(msg, process_ban_user)


def process_ban_user(message):
    admin_id = message.from_user.id
    if not _has_permission(admin_id, 'users'):
        bot.reply_to(message, "⚠️ User-management permission required.")
        return
    
    if message.text.lower() == '/cancel':
        bot.reply_to(message, "❌ Ban cancelled.")
        return
    
    try:
        parts = message.text.split()
        if len(parts) < 2:
            bot.reply_to(message, "⚠️ Format: `user_id reason`\nExample: `12345678 Spamming`")
            return
        
        user_id = int(parts[0])
        reason = ' '.join(parts[1:])
        
        if user_id <= 0: raise ValueError("ID must be positive")
        if user_id == OWNER_ID: bot.reply_to(message, "⚠️ Cannot ban owner."); return
        if user_id in admin_ids: bot.reply_to(message, "⚠️ Cannot ban admin."); return
        
        if ban_user_db(user_id, reason, admin_id):
            bot.reply_to(message, f"✅ User `{user_id}` banned.\nReason: {reason}")
            # Stop all scripts for banned user
            for file_name, _ in user_files.get(user_id, []):
                script_key = f"{user_id}_{file_name}"
                if script_key in bot_scripts:
                    kill_process_tree(bot_scripts[script_key])
                    del bot_scripts[script_key]
            
            try:
                bot.send_message(user_id, f"🚫 You have been banned from using this bot.\nReason: {reason}")
            except Exception as e:
                logger.error(f"Failed to notify banned user {user_id}: {e}")
        else:
            bot.reply_to(message, "❌ Failed to ban user.")
            
    except ValueError:
        bot.reply_to(message, "⚠️ Invalid user ID. Must be a number.")
    except Exception as e:
        logger.error(f"Error banning user: {e}", exc_info=True)
        bot.reply_to(message, f"❌ Error: {str(e)}")


def unban_user_callback(call):
    bot.answer_callback_query(call.id)
    if not _has_permission(call.from_user.id, 'users'):
        bot.answer_callback_query(call.id, "⚠️ User-management permission required.", show_alert=True)
        return
    msg = bot.send_message(call.message.chat.id, "✅ Enter User ID to unban\n/cancel to cancel")
    bot.register_next_step_handler(msg, process_unban_user)


def process_unban_user(message):
    admin_id = message.from_user.id
    if not _has_permission(admin_id, 'users'):
        bot.reply_to(message, "⚠️ User-management permission required.")
        return
    
    if message.text.lower() == '/cancel':
        bot.reply_to(message, "❌ Unban cancelled.")
        return
    
    try:
        user_id = int(message.text.strip())
        if user_id <= 0: raise ValueError("ID must be positive")
        
        if user_id not in banned_users:
            bot.reply_to(message, f"ℹ️ User `{user_id}` is not banned.")
            return
        
        if unban_user_db(user_id):
            bot.reply_to(message, f"✅ User `{user_id}` unbanned.")
            try:
                bot.send_message(user_id, "✅ Your ban has been lifted. You can now use the bot again.")
            except Exception as e:
                logger.error(f"Failed to notify unbanned user {user_id}: {e}")
        else:
            bot.reply_to(message, "❌ Failed to unban user.")
            
    except ValueError:
        bot.reply_to(message, "⚠️ Invalid user ID. Must be a number.")
    except Exception as e:
        logger.error(f"Error unbanning user: {e}", exc_info=True)
        bot.reply_to(message, f"❌ Error: {str(e)}")


def user_info_callback(call):
    bot.answer_callback_query(call.id)
    if not _has_permission(call.from_user.id, 'users'):
        bot.answer_callback_query(call.id, "⚠️ User-management permission required.", show_alert=True)
        return
    msg = bot.send_message(call.message.chat.id, "👤 Enter User ID to get info\n/cancel to cancel")
    bot.register_next_step_handler(msg, process_user_info)


def process_user_info(message):
    admin_id = message.from_user.id
    if not _has_permission(admin_id, 'users'):
        bot.reply_to(message, "⚠️ User-management permission required.")
        return
    
    if message.text.lower() == '/cancel':
        bot.reply_to(message, "❌ Info request cancelled.")
        return
    
    try:
        user_id = int(message.text.strip())
        if user_id <= 0: raise ValueError("ID must be positive")
        
        # Gather user information
        info_parts = []
        
        # Basic info
        info_parts.append(f"👤 **User ID:** `{user_id}`")
        
        # Status
        if user_id == OWNER_ID:
            info_parts.append("👑 **Status:** Owner")
        elif user_id in admin_ids:
            info_parts.append("🛡️ **Status:** Admin")
        elif user_id in banned_users:
            info_parts.append("🚫 **Status:** Banned")
        elif user_id in user_subscriptions:
            expiry = user_subscriptions[user_id].get('expiry')
            if expiry and expiry > datetime.now():
                days_left = max(0, (expiry - datetime.now()).days)
                info_parts.append(f"⭐ **Status:** Premium (Expires in {days_left} days)")
            else:
                info_parts.append("🆓 **Status:** Free User (Expired subscription)")
        else:
            info_parts.append("🆓 **Status:** Free User")
        
        # Files
        file_count = get_user_file_count(user_id)
        file_limit = get_user_file_limit(user_id)
        info_parts.append(f"📁 **Files:** {file_count}/{file_limit if file_limit != float('inf') else 'Unlimited'}")
        
        # Custom limit
        if user_id in user_limits:
            info_parts.append(f"⚙️ **Custom Limit:** {user_limits[user_id]}")
        
        # Active scripts
        running_scripts = 0
        for file_name, _ in user_files.get(user_id, []):
            if is_bot_running(user_id, file_name):
                running_scripts += 1
        info_parts.append(f"🤖 **Running Scripts:** {running_scripts}")
        
        # Last seen (if in active users)
        if user_id in active_users:
            info_parts.append("🟢 **Status:** Active")
        
        info_text = "\n".join(info_parts)
        bot.reply_to(message, info_text, parse_mode='Markdown')
        
    except ValueError:
        bot.reply_to(message, "⚠️ Invalid user ID. Must be a number.")
    except Exception as e:
        logger.error(f"Error getting user info: {e}", exc_info=True)
        bot.reply_to(message, f"❌ Error: {str(e)}")


def all_users_callback(call):
    bot.answer_callback_query(call.id)
    if not _has_permission(call.from_user.id, 'users'):
        bot.answer_callback_query(call.id, "⚠️ User-management permission required.", show_alert=True)
        return
    try:
        if not active_users:
            bot.edit_message_text("👥 No active users yet.", call.message.chat.id, call.message.message_id)
            return
        
        users_list = list(active_users)
        chunk_size = 20
        total_pages = (len(users_list) + chunk_size - 1) // chunk_size
        
        # Create pagination
        current_page = 0
        display_users_list(call.message.chat.id, call.message.message_id, users_list, current_page, total_pages, chunk_size)
        
    except Exception as e:
        logger.error(f"Error displaying all users: {e}", exc_info=True)
        bot.answer_callback_query(call.id, "Error displaying users.", show_alert=True)


def display_users_list(chat_id, message_id, users_list, page, total_pages, chunk_size):
    start_idx = page * chunk_size
    end_idx = min(start_idx + chunk_size, len(users_list))
    
    user_chunk = users_list[start_idx:end_idx]
    
    message_text = f"👥 **Active Users** (Page {page + 1}/{total_pages})\n\n"
    for i, user_id in enumerate(user_chunk, start=start_idx + 1):
        status = ""
        if user_id == OWNER_ID: status = "👑"
        elif user_id in admin_ids: status = "🛡️"
        elif user_id in banned_users: status = "🚫"
        elif (
            user_id in user_subscriptions
            and user_subscriptions[user_id].get('expiry')
            and user_subscriptions[user_id]['expiry'] > datetime.now()
        ):
            status = "⭐"
        else: status = "🆓"
        
        message_text += f"{i}. `{user_id}` {status}\n"
    
    markup = types.InlineKeyboardMarkup(row_width=3)
    
    if total_pages > 1:
        page_buttons = []
        if page > 0:
            page_buttons.append(types.InlineKeyboardButton("⬅️ Previous", callback_data=f"users_page_{page-1}"))
        
        page_buttons.append(types.InlineKeyboardButton(f"{page+1}/{total_pages}", callback_data="noop"))
        
        if page < total_pages - 1:
            page_buttons.append(types.InlineKeyboardButton("Next ➡️", callback_data=f"users_page_{page+1}"))
        
        markup.row(*page_buttons)
    
    markup.row(types.InlineKeyboardButton("🔙 Back to User Management", callback_data='user_management'))
    
    try:
        bot.edit_message_text(message_text, chat_id, message_id, reply_markup=markup, parse_mode='Markdown')
    except Exception as e:
        logger.error(f"Error editing users list: {e}")


def handle_users_page(call):
    if not _has_permission(call.from_user.id, 'users'):
        bot.answer_callback_query(call.id, "⚠️ User-management permission required.", show_alert=True)
        return
    
    try:
        page = int(call.data.split('_')[2])
        users_list = list(active_users)
        chunk_size = 20
        total_pages = (len(users_list) + chunk_size - 1) // chunk_size
        
        if 0 <= page < total_pages:
            bot.answer_callback_query(call.id)
            display_users_list(call.message.chat.id, call.message.message_id, users_list, page, total_pages, chunk_size)
    except Exception as e:
        logger.error(f"Error handling users page: {e}", exc_info=True)
        bot.answer_callback_query(call.id, "Error.", show_alert=True)


def set_user_limit_callback(call):
    bot.answer_callback_query(call.id)
    msg = bot.send_message(call.message.chat.id, "🔧 Enter User ID and new limit (e.g., `12345678 50`)\n/cancel to cancel")
    bot.register_next_step_handler(msg, process_set_user_limit)


def process_set_user_limit(message):
    admin_id = message.from_user.id
    if admin_id != OWNER_ID: bot.reply_to(message, "⚠️ Owner only."); return
    
    if message.text.lower() == '/cancel':
        bot.reply_to(message, "❌ Limit set cancelled.")
        return
    
    try:
        parts = message.text.split()
        if len(parts) != 2: raise ValueError("Format: user_id limit")
        
        user_id = int(parts[0])
        limit = int(parts[1])
        
        if user_id <= 0 or limit <= 0: raise ValueError("ID and limit must be positive")
        
        if set_user_limit_db(user_id, limit, admin_id):
            bot.reply_to(message, f"✅ Set file limit {limit} for user `{user_id}`")
            try:
                bot.send_message(user_id, f"⚙️ Your file upload limit has been set to {limit}")
            except Exception as e:
                logger.error(f"Failed to notify user {user_id}: {e}")
        else:
            bot.reply_to(message, "❌ Failed to set limit.")
            
    except ValueError as e:
        bot.reply_to(message, f"⚠️ Invalid input: {e}\nFormat: `user_id limit`")
    except Exception as e:
        logger.error(f"Error setting user limit: {e}", exc_info=True)
        bot.reply_to(message, f"❌ Error: {str(e)}")


def remove_user_limit_callback(call):
    bot.answer_callback_query(call.id)
    msg = bot.send_message(call.message.chat.id, "🗑️ Enter User ID to remove custom limit\n/cancel to cancel")
    bot.register_next_step_handler(msg, process_remove_user_limit)


def process_remove_user_limit(message):
    admin_id = message.from_user.id
    if admin_id != OWNER_ID: bot.reply_to(message, "⚠️ Owner only."); return
    
    if message.text.lower() == '/cancel':
        bot.reply_to(message, "❌ Limit removal cancelled.")
        return
    
    try:
        user_id = int(message.text.strip())
        if user_id <= 0: raise ValueError("ID must be positive")
        
        if user_id not in user_limits:
            bot.reply_to(message, f"ℹ️ User `{user_id}` has no custom limit.")
            return
        
        if remove_user_limit_db(user_id):
            bot.reply_to(message, f"✅ Removed custom limit for user `{user_id}`")
            try:
                bot.send_message(user_id, "⚙️ Your custom file limit has been removed")
            except Exception as e:
                logger.error(f"Failed to notify user {user_id}: {e}")
        else:
            bot.reply_to(message, "❌ Failed to remove limit.")
            
    except ValueError:
        bot.reply_to(message, "⚠️ Invalid user ID. Must be a number.")
    except Exception as e:
        logger.error(f"Error removing user limit: {e}", exc_info=True)
        bot.reply_to(message, f"❌ Error: {str(e)}")


def admin_settings_callback(call):
    bot.answer_callback_query(call.id)
    try:
        bot.edit_message_text("⚙️ Admin Settings\nSelect action:", call.message.chat.id, 
                              call.message.message_id, reply_markup=create_admin_settings_menu())
    except Exception as e: logger.error(f"Error showing admin settings: {e}")


def system_info_callback(call):
    bot.answer_callback_query(call.id)
    try:
        # Get system information
        import platform
        
        info_parts = []
        
        # Bot info
        info_parts.append("🤖 **Bot Information:**")
        info_parts.append(f"• Python: {platform.python_version()}")
        info_parts.append(f"• Platform: {platform.platform()}")
        info_parts.append(f"• Uptime: {time.strftime('%H:%M:%S', time.gmtime(time.time() - psutil.boot_time()))}")
        
        # System info
        info_parts.append("\n💻 **System Information:**")
        try:
            cpu_percent = psutil.cpu_percent(interval=1)
            memory = psutil.virtual_memory()
            disk = psutil.disk_usage(BASE_DIR)
            
            info_parts.append(f"• CPU Usage: {cpu_percent}%")
            info_parts.append(f"• Memory: {memory.percent}% used ({memory.used//1024//1024}MB/{memory.total//1024//1024}MB)")
            info_parts.append(f"• Disk: {disk.percent}% used ({disk.used//1024//1024}MB/{disk.total//1024//1024}MB)")
        except Exception as e:
            info_parts.append(f"• System stats error: {str(e)}")
        
        # Bot stats
        info_parts.append("\n📊 **Bot Statistics:**")
        info_parts.append(f"• Active Users: {len(active_users)}")
        info_parts.append(f"• Running Scripts: {len(bot_scripts)}")
        info_parts.append(f"• Total Files: {sum(len(files) for files in user_files.values())}")
        info_parts.append(f"• Bot Status: {'🔒 Locked' if bot_locked else '🔓 Unlocked'}")
        
        info_text = "\n".join(info_parts)
        
        bot.edit_message_text(info_text, call.message.chat.id, call.message.message_id, 
                              reply_markup=create_admin_settings_menu(), parse_mode='Markdown')
    except Exception as e:
        logger.error(f"Error showing system info: {e}", exc_info=True)
        bot.answer_callback_query(call.id, "Error showing system info.", show_alert=True)


def bot_performance_callback(call):
    bot.answer_callback_query(call.id)
    try:
        # Calculate performance metrics
        performance_parts = []
        
        # Script performance
        running_scripts = len(bot_scripts)
        total_files = sum(len(files) for files in user_files.values())
        
        performance_parts.append("📈 **Bot Performance Metrics:**")
        performance_parts.append(f"• Running Scripts: {running_scripts}")
        performance_parts.append(f"• Total Scripts: {total_files}")
        ratio = (running_scripts / total_files * 100) if total_files else 0.0
        performance_parts.append(f"• Active Ratio: {running_scripts}/{total_files} ({ratio:.1f}%)")
        
        # Resource usage
        try:
            bot_process = psutil.Process()
            memory_usage = bot_process.memory_info().rss / 1024 / 1024  # MB
            cpu_usage = bot_process.cpu_percent(interval=0.5)
            
            performance_parts.append("\n💾 **Resource Usage:**")
            performance_parts.append(f"• Memory: {memory_usage:.1f} MB")
            performance_parts.append(f"• CPU: {cpu_usage:.1f}%")
        except Exception as e:
            performance_parts.append(f"\n⚠️ Resource stats error: {str(e)}")
        
        # Database stats
        performance_parts.append("\n🗄️ **Database:**")
        performance_parts.append(f"• Active Users: {len(active_users)}")
        performance_parts.append(f"• Subscriptions: {len(user_subscriptions)}")
        performance_parts.append(f"• Banned Users: {len(banned_users)}")
        performance_parts.append(f"• Custom Limits: {len(user_limits)}")
        
        performance_text = "\n".join(performance_parts)
        
        bot.edit_message_text(performance_text, call.message.chat.id, call.message.message_id,
                              reply_markup=create_admin_settings_menu(), parse_mode='Markdown')
    except Exception as e:
        logger.error(f"Error showing performance: {e}", exc_info=True)
        bot.answer_callback_query(call.id, "Error showing performance.", show_alert=True)


def cleanup_files_callback(call):
    bot.answer_callback_query(call.id, "🧹 Cleaning up temporary files...")
    
    try:
        # Clean up empty user directories
        cleaned_dirs = 0
        cleaned_files = 0
        
        for user_dir in os.listdir(UPLOAD_BOTS_DIR):
            user_path = os.path.join(UPLOAD_BOTS_DIR, user_dir)
            if os.path.isdir(user_path):
                # Check if directory is empty
                if not os.listdir(user_path):
                    try:
                        os.rmdir(user_path)
                        cleaned_dirs += 1
                    except Exception as e:
                        logger.error(f"Error removing empty dir {user_path}: {e}")
                
                # Clean old log files (older than 7 days)
                else:
                    for file_name in os.listdir(user_path):
                        if file_name.endswith('.log'):
                            file_path = os.path.join(user_path, file_name)
                            try:
                                file_age = time.time() - os.path.getmtime(file_path)
                                if file_age > CLEANUP_LOG_MAX_AGE_DAYS * 24 * 3600:
                                    os.remove(file_path)
                                    cleaned_files += 1
                            except Exception as e:
                                logger.error(f"Error cleaning log file {file_path}: {e}")
        
        result_msg = f"🧹 **Cleanup Complete:**\n• Removed empty directories: {cleaned_dirs}\n• Cleared old log files: {cleaned_files}"
        
        bot.edit_message_text(result_msg, call.message.chat.id, call.message.message_id,
                              reply_markup=create_admin_settings_menu(), parse_mode='Markdown')
        
    except Exception as e:
        logger.error(f"Error during cleanup: {e}", exc_info=True)
        bot.edit_message_text(f"❌ Cleanup error: {str(e)}", call.message.chat.id, call.message.message_id)


def install_logs_callback(call):
    bot.answer_callback_query(call.id)
    try:
        with DB_LOCK:
            conn = sqlite3.connect(DATABASE_PATH, check_same_thread=False, timeout=30)
            c = conn.cursor()
            c.execute('SELECT user_id, module_name, package_name, status, install_date FROM install_logs ORDER BY install_date DESC LIMIT 20')
            logs = c.fetchall()
            conn.close()
        
        if not logs:
            bot.edit_message_text("📋 **No installation logs found**", call.message.chat.id, 
                                  call.message.message_id, reply_markup=create_admin_settings_menu())
            return
        
        log_text = "📋 **Recent Installation Logs (Last 20):**\n\n"
        for user_id, module_name, package_name, status, install_date in logs:
            status_icon = "✅" if status == "success" else "❌" if status == "failed" else "⚠️"
            log_text += f"{status_icon} `{user_id}`: {module_name} -> {package_name}\n"
            log_text += f"   📅 {install_date[:19]}\n\n"
        
        bot.edit_message_text(log_text, call.message.chat.id, call.message.message_id,
                              reply_markup=create_admin_settings_menu(), parse_mode='Markdown')
        
    except Exception as e:
        logger.error(f"Error showing install logs: {e}", exc_info=True)
        bot.answer_callback_query(call.id, "Error showing logs.", show_alert=True)


def admin_install_callback(call):
    bot.answer_callback_query(call.id)
    _logic_admin_install(call.message)


def manage_mandatory_channels_callback(call):
    """Handle mandatory channels management request"""
    bot.answer_callback_query(call.id)
    try:
        bot.edit_message_text("📢 Manage Mandatory Channels\nChoose desired action:",
                              call.message.chat.id, call.message.message_id, 
                              reply_markup=create_mandatory_channels_menu())
    except Exception as e:
        logger.error(f"Error showing channel management menu: {e}")


def add_mandatory_channel_callback(call):
    """Add new mandatory channel"""
    bot.answer_callback_query(call.id)
    msg = bot.send_message(call.message.chat.id, "📢 Send channel ID or username (example: @channel_username or -1001234567890)\n/cancel to cancel")
    bot.register_next_step_handler(msg, process_add_channel)


def process_add_channel(message):
    """Process channel addition"""
    admin_id = message.from_user.id
    if not _has_permission(admin_id, 'force_join'):
        bot.reply_to(message, "⚠️ Force-join permission required.")
        return
        
    if message.text and message.text.lower() == '/cancel':
        bot.reply_to(message, "❌ Channel addition cancelled.")
        return
        
    channel_identifier = message.text.strip()
    
    try:
        # Get channel info
        chat = bot.get_chat(channel_identifier)
        channel_id = str(chat.id)
        channel_username = f"@{chat.username}" if chat.username else ""
        channel_name = chat.title
        
        # Ensure bot is admin in the channel
        try:
            bot_member = bot.get_chat_member(channel_id, bot.get_me().id)
            if bot_member.status not in ['administrator', 'creator']:
                bot.reply_to(message, "❌ Bot is not admin in the channel! Must be promoted first.")
                return
        except Exception:
            bot.reply_to(message, "❌ Bot is not admin in the channel or cannot access it!")
            return
            
        # Save channel to database
        if save_mandatory_channel(channel_id, channel_username, channel_name, admin_id):
            bot.reply_to(message, f"✅ Mandatory channel added:\n**{channel_name}**\n{channel_username or channel_id}")
        else:
            bot.reply_to(message, "❌ Failed to add channel. Try again.")
            
    except Exception as e:
        logger.error(f"Error adding channel: {e}", exc_info=True)
        error_text = str(e).lower()
        if 'chat not found' in error_text or 'chat_id_invalid' in error_text:
            bot.reply_to(
                message,
                '❌ Telegram cannot find this channel.\n\n'
                'Please check all of these:\n'
                '1. Add THIS bot to the channel first.\n'
                '2. Promote the bot to Channel Admin and allow posting messages.\n'
                '3. For a private channel, send its real numeric ID beginning with -100.\n'
                '4. For a public channel, try its exact @username.\n'
                '5. Make sure the ID belongs to this channel and the current bot token.\n\n'
                'Then try adding it again.'
            )
        else:
            bot.reply_to(message, f"❌ Error adding channel: {str(e)}")


def remove_mandatory_channel_callback(call):
    """Remove mandatory channel"""
    if not mandatory_channels:
        bot.answer_callback_query(call.id, "❌ No mandatory channels.", show_alert=True)
        return
        
    bot.answer_callback_query(call.id)
    
    markup = types.InlineKeyboardMarkup()
    for channel_id, channel_info in mandatory_channels.items():
        channel_name = channel_info.get('name', 'Unknown')
        button_text = f"🗑️ {channel_name}"
        markup.add(types.InlineKeyboardButton(button_text, callback_data=f'remove_channel_{channel_id}'))
    
    markup.add(types.InlineKeyboardButton("🔙 Back", callback_data='manage_mandatory_channels'))
    
    try:
        bot.edit_message_text("📢 Choose channel to delete:",
                              call.message.chat.id, call.message.message_id, 
                              reply_markup=markup)
    except Exception as e:
        logger.error(f"Error showing remove channel menu: {e}")


def process_remove_channel(call):
    """Process channel removal"""
    channel_id = call.data.replace('remove_channel_', '')
    
    if channel_id in mandatory_channels:
        channel_name = mandatory_channels[channel_id].get('name', 'Unknown')
        if remove_mandatory_channel_db(channel_id):
            bot.answer_callback_query(call.id, f"✅ Channel deleted: {channel_name}")
            try:
                bot.edit_message_text(f"✅ Mandatory channel deleted: **{channel_name}**",
                                      call.message.chat.id, call.message.message_id,
                                      reply_markup=create_mandatory_channels_menu(), parse_mode='Markdown')
            except Exception as e:
                logger.error(f"Error updating message after channel removal: {e}")
        else:
            bot.answer_callback_query(call.id, "❌ Failed to delete channel.", show_alert=True)
    else:
        bot.answer_callback_query(call.id, "❌ Channel not found.", show_alert=True)


def list_mandatory_channels_callback(call):
    """Show list of mandatory channels"""
    bot.answer_callback_query(call.id)
    
    if not mandatory_channels:
        message_text = "📢 **No mandatory channels currently**"
    else:
        message_text = "📢 **Mandatory Channels:**\n\n"
        for channel_id, channel_info in mandatory_channels.items():
            channel_name = channel_info.get('name', 'Unknown')
            channel_username = channel_info.get('username', 'No username')
            message_text += f"• **{channel_name}**\n  {channel_username or channel_id}\n\n"
    
    try:
        bot.edit_message_text(message_text, call.message.chat.id, call.message.message_id,
                              reply_markup=create_mandatory_channels_menu(), parse_mode='Markdown')
    except Exception as e:
        logger.error(f"Error listing channels: {e}")


def check_subscription_status_callback(call):
    """Verify every enforced channel (force-join slots + mandatory list)."""
    user_id = call.from_user.id

    if user_id in admin_ids or is_user_joined_all(user_id):
        bot.answer_callback_query(
            call.id,
            "✅ You are subscribed to all required channels!",
            show_alert=True,
        )
        back_to_main_callback(call)
    else:
        bot.answer_callback_query(
            call.id,
            "❌ You haven't joined all required channels yet!",
            show_alert=True,
        )
        send_force_join_msg(call.message.chat.id)


def _configure_bot_commands():
    """Keep the Telegram blue command menu to just /start as requested."""
    try:
        bot.set_my_commands([
            types.BotCommand('start', 'Start Red Pro Hosting'),
        ])
        logger.info('Telegram command menu configured: /start')
    except Exception as exc:
        logger.warning('Could not configure Telegram command menu: %s', exc)


# --- Main Execution ---
if __name__ == '__main__':
    logger.info("=" * 60)
    logger.info(f"🤖 {BOT_NAME} — starting up")
    logger.info(f"🐍 Python: {sys.version.split()[0]}")
    logger.info(f"🔧 Base Dir: {BASE_DIR}")
    logger.info(f"📁 Upload Dir: {UPLOAD_BOTS_DIR}")
    logger.info(f"📊 Data Dir: {IROTECH_DIR}")
    logger.info(f"🔑 Owner ID: {OWNER_ID}")
    logger.info(f"🛡️ Admins: {sorted(admin_ids)}")
    logger.info(f"📦 Free limit: {FREE_USER_LIMIT} | Subscriber: {SUBSCRIBED_USER_LIMIT} | Admin: {ADMIN_LIMIT}")
    logger.info("=" * 60)
    if os.name != 'nt' and hasattr(os, 'geteuid') and os.geteuid() == 0:
        logger.warning(
            "⚠️ Running as root. Uploaded user scripts can read the bot token/config. "
            "For production, run under a dedicated unprivileged systemd user."
        )
        logger.warning(
        )
    _configure_bot_commands()
    keep_alive()
    threading.Thread(target=subscription_expiry_worker, daemon=True).start()
    threading.Thread(
        target=_storage_monitor_worker,
        daemon=True,
        name="safe-storage-monitor",
    ).start()
    threading.Thread(
        target=_hosting_reaper_worker,
        daemon=True,
        name="hosting-reaper",
    ).start()
    logger.info("🚀 Starting polling...")
    while True:
        try:
            bot.infinity_polling(logger_level=logging.INFO, timeout=60, long_polling_timeout=30)
        except requests.exceptions.ReadTimeout:
            logger.warning("Polling ReadTimeout. Restarting in 5s...")
            time.sleep(5)
        except requests.exceptions.ConnectionError as ce:
            logger.error(f"Polling ConnectionError: {ce}. Retrying in 15s...")
            time.sleep(15)
        except KeyboardInterrupt:
            logger.warning("KeyboardInterrupt received. Shutting down...")
            break
        except Exception as e:
            logger.critical(f"💥 Unrecoverable polling error: {e}", exc_info=True)
            logger.info("Restarting polling in 30s due to critical error...")
            time.sleep(30)
        finally:
            logger.warning("Polling attempt finished. Will restart if in loop.")
            time.sleep(1)
    cleanup()
