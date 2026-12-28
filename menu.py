#!/usr/bin/env python3
"""Local management screen for the Mellojoy bot prototype."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import stat
import time
import shutil
import subprocess
import tempfile
import urllib.request
import zipfile
import sys
import threading
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse
from pathlib import Path


BASE_DIR = Path(__file__).resolve().parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

import bot as bot_module
CONFIG_PATH = BASE_DIR / "config.json"
EXAMPLE_PATH = BASE_DIR / "config.example.json"
HOST = "127.0.0.1"
PORT = 8765

processes: dict[str, subprocess.Popen] = {}
LOG_PATH = BASE_DIR / "logs" / "menu-process.log"
VERSION = (BASE_DIR / "VERSION").read_text(encoding="utf-8").strip() if (BASE_DIR / "VERSION").exists() else "dev"
lock = threading.Lock()


def load_config() -> dict:
    if not CONFIG_PATH.exists():
        CONFIG_PATH.write_text(EXAMPLE_PATH.read_text(encoding="utf-8"), encoding="utf-8")
    return json.loads(CONFIG_PATH.read_text(encoding="utf-8"))


def save_config(data: dict) -> None:
    current = load_config()
    profiles = current.get("profiles", [])
    emails = data.get("emails", [])
    for index, profile in enumerate(profiles):
        profile["email"] = emails[index].strip() if index < len(emails) and emails[index].strip() else None
    proxies = [line.strip() or None for line in data.get("proxies_text", "").splitlines()]
    while len(proxies) < len(profiles):
        proxies.append(None)
    current["proxies"] = proxies[: len(profiles)]
    current["buy_all"] = bool(data.get("buy_all", True))
    current["keywords"] = [line.strip() for line in data.get("keywords_text", "").splitlines() if line.strip()]
    current["exclude_keywords"] = [line.strip() for line in data.get("exclude_keywords_text", "").splitlines() if line.strip()]
    current["quantity_per_product"] = int(data.get("quantity_per_product", 3))
    current["max_product_kinds"] = int(data.get("max_product_kinds", 4))
    current["inventory_poll_seconds"] = float(data.get("inventory_poll_seconds", 0.4))
    current["payment_method"] = data.get("payment_method", "google_pay")
    current["cart_url"] = data.get("cart_url", current.get("cart_url", "")).strip()
    current["frame_url"] = data.get("frame_url", current.get("frame_url", "")).strip()
    current["release_time"] = data.get("release_time", current.get("release_time", "12:00:00")).strip()
    current["seat_range"] = {
        "start_time": data.get("seat_start_time", "11:04"),
        "end_time": data.get("seat_end_time", "11:17"),
        "tabs_per_account": int(data.get("tabs_per_account", 3)),
    }
    CONFIG_PATH.write_text(json.dumps(current, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def public_config() -> dict:
    config = load_config()
    return {
        "emails": [profile.get("email") or "" for profile in config.get("profiles", [])],
        "proxies_text": "\n".join(proxy or "" for proxy in config.get("proxies", [])),
        "buy_all": config.get("buy_all", True),
        "keywords_text": "\n".join(config.get("keywords", [])),
        "exclude_keywords_text": "\n".join(config.get("exclude_keywords", [])),
        "quantity_per_product": config.get("quantity_per_product", 3),
        "max_product_kinds": config.get("max_product_kinds", 4),
        "inventory_poll_seconds": config.get("inventory_poll_seconds", 0.4),
        "payment_method": config.get("payment_method", "google_pay"),
        "cart_url": config.get("cart_url", ""),
        "frame_url": config.get("frame_url", ""),
        "release_time": config.get("release_time", "12:00:00"),
        "seat_start_time": (config.get("seat_range") or {}).get("start_time", "11:04"),
        "seat_end_time": (config.get("seat_range") or {}).get("end_time", "11:17"),
        "tabs_per_account": (config.get("seat_range") or {}).get("tabs_per_account", 3),
    }


def start_process(name: str, args: list[str]) -> dict:
    with lock:
        current = processes.get(name)
        if current and current.poll() is None:
            return {"ok": False, "message": f"{name} はすでに起動しています"}
        LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
        log_handle = LOG_PATH.open("a", encoding="utf-8")
        log_handle.write(f"\n=== {name} start ===\n")
        log_handle.flush()
        process = subprocess.Popen(
            [sys.executable, "-u", str(BASE_DIR / "bot.py"), *args],
            cwd=BASE_DIR,
            stdout=log_handle,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        processes[name] = process
    return {"ok": True, "message": f"{name} を起動しました"}


def queue_monitor() -> dict:
    path = BASE_DIR / "logs" / "queue-monitor.json"
    if not path.exists():
        return {"updated_at": None, "seats": {}}
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return {"updated_at": None, "seats": {}}


def log_files() -> list[str]:
    files = []
    if LOG_PATH.exists():
        files.append(LOG_PATH.name)
    log_dir = BASE_DIR / "logs"
    if log_dir.exists():
        files.extend(path.name for path in sorted(log_dir.glob("run-*.log"), reverse=True))
    return files


def log_tail(lines: int = 500, name: str | None = None) -> str:
    path = BASE_DIR / "logs" / Path(name).name if name else LOG_PATH
    if not path.exists():
        return "まだログはありません"
    return "\n".join(path.read_text(encoding="utf-8", errors="replace").splitlines()[-lines:])


INSTANT_PASS_SECONDS = 60


def _parse_hms(value: str | None) -> int | None:
    if not value:
        return None
    parts = str(value).strip().split(":")
    try:
        nums = [int(part) for part in parts]
    except ValueError:
        return None
    if len(nums) == 3:
        return nums[0] * 3600 + nums[1] * 60 + nums[2]
    if len(nums) == 2:
        return nums[0] * 3600 + nums[1] * 60
    return None


def format_log_copy(monitor: dict | None = None, log_text: str | None = None) -> str:
    """コピペ用テキスト: 席ごとの枠入り・通過・即通過判定 + 最新ログ。

    既存の解析コピー（枠取り→通過）と統合し、重複させない。
    """
    monitor = monitor if monitor is not None else queue_monitor()
    seats = sorted(
        (monitor.get("seats") or {}).values(),
        key=lambda x: (x.get("window") or 0, x.get("account") or 0),
    )
    lines = ["席\t枠入り\t通過\t即通過\t状態"]
    for seat in seats:
        frame = seat.get("frame_at") or "-"
        checkout = seat.get("checkout_at") or "-"
        frame_sec = _parse_hms(seat.get("frame_at"))
        checkout_sec = _parse_hms(seat.get("checkout_at"))
        if frame_sec is not None and checkout_sec is not None:
            diff = checkout_sec - frame_sec
            if diff < 0:
                diff += 24 * 3600
            instant = f"即通過（{diff}秒）" if diff <= INSTANT_PASS_SECONDS else f"待ち{diff}秒"
        elif checkout_sec is not None:
            instant = "通過済み（枠入り不明）"
        else:
            instant = "未通過"
        lines.append(f"{seat.get('label','-')}\t{frame}\t{checkout}\t{instant}\t{seat.get('state','unknown')}")
    if not seats:
        lines.append("（席データはまだありません）")
    text = log_text if log_text is not None else log_tail()
    lines.extend(["", "--- 最新ログ ---", text])
    return "\n".join(lines)


def version_tuple(value: str) -> tuple[int, ...]:
    return tuple(int(part) for part in value.strip().lstrip("v").split(".") if part.isdigit())


def check_update() -> dict:
    config = load_config()
    update_url = str(config.get("update_url", "")).strip()
    if not update_url:
        return {"ok": False, "version": VERSION, "message": "更新URLが未設定です"}
    with urllib.request.urlopen(update_url, timeout=10) as response:
        info = json.loads(response.read().decode("utf-8"))
    latest = str(info.get("version", ""))
    return {
        "ok": True,
        "version": VERSION,
        "latest": latest,
        "update_available": version_tuple(latest) > version_tuple(VERSION),
        "zip_url": info.get("zip_url", ""),
        "sha256": str(info.get("sha256", "")).strip().lower(),
        "notes": info.get("notes", ""),
    }


# 更新時に絶対に上書き・削除しないもの（設定・ログイン状態・ログ・仮想環境・バックアップ）
UPDATE_PRESERVE = {"config.json", "profiles", "logs", ".venv", "backups", "__pycache__"}


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with Path(path).open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def verify_sha256(path: Path, expected: str) -> None:
    """update.json の sha256 とダウンロードZIPを照合する。不一致・未記載は更新中止。"""
    expected = str(expected or "").strip().lower()
    if len(expected) != 64 or any(c not in "0123456789abcdef" for c in expected):
        raise ValueError("update.json に正しい sha256 がありません。更新を中止しました")
    actual = sha256_file(path)
    if not hmac.compare_digest(actual, expected):
        raise ValueError("ZIPのSHA-256が一致しません。更新を中止しました")


def safe_extract_zip(zip_path: Path, extract_dir: Path) -> None:
    """パストラバーサル対策つきでZIPを展開する。

    絶対パス・ドライブ指定・「..」・展開先の外へ出るパス・シンボリックリンクは拒否する。
    """
    extract_dir = Path(extract_dir)
    extract_dir.mkdir(parents=True, exist_ok=True)
    root = extract_dir.resolve()
    with zipfile.ZipFile(zip_path) as archive:
        for member in archive.infolist():
            name = member.filename.replace("\\", "/")
            if not name or name.endswith("/"):
                continue
            parts = [part for part in name.split("/") if part not in ("", ".")]
            if (
                name.startswith("/")
                or (len(name) >= 2 and name[1] == ":")  # C: などのドライブ指定
                or ".." in parts
                or not parts
            ):
                raise ValueError(f"不正なパスを含むZIPです: {member.filename}")
            # Unix系シンボリックリンクは展開先外を指しうるため拒否
            mode = (member.external_attr >> 16) & 0xFFFF
            if mode and stat.S_ISLNK(mode):
                raise ValueError(f"シンボリックリンクを含むZIPです: {member.filename}")
            target = root.joinpath(*parts)
            if root != target and root not in target.parents:
                raise ValueError(f"展開先の外へ出るパスです: {member.filename}")
            target.parent.mkdir(parents=True, exist_ok=True)
            with archive.open(member) as src, target.open("wb") as dst:
                shutil.copyfileobj(src, dst)


def create_backup(base_dir: Path) -> Path:
    """更新前に既存ファイル（設定・プロファイル・ログ等を除く）を backups/ へ退避する。"""
    base_dir = Path(base_dir)
    stamp = time.strftime("%Y%m%d-%H%M%S")
    backup_dir = base_dir / "backups" / f"backup-{stamp}"
    suffix = 1
    while backup_dir.exists():
        suffix += 1
        backup_dir = base_dir / "backups" / f"backup-{stamp}-{suffix}"
    backup_dir.mkdir(parents=True)
    for item in sorted(base_dir.iterdir()):
        if item.name in UPDATE_PRESERVE:
            continue
        if item.is_dir() and not item.is_symlink():
            shutil.copytree(item, backup_dir / item.name)
        elif item.is_file():
            shutil.copy2(item, backup_dir / item.name)
    return backup_dir


def restore_backup(base_dir: Path, backup_dir: Path) -> None:
    """バックアップから元の状態へ戻す。設定・プロファイル・ログ等には触れない。"""
    base_dir = Path(base_dir)
    backup_dir = Path(backup_dir)
    for item in list(base_dir.iterdir()):
        if item.name in UPDATE_PRESERVE:
            continue
        if item.is_dir() and not item.is_symlink():
            shutil.rmtree(item)
        else:
            item.unlink()
    for item in sorted(backup_dir.iterdir()):
        if item.name in UPDATE_PRESERVE:
            continue
        if item.is_dir():
            shutil.copytree(item, base_dir / item.name)
        else:
            shutil.copy2(item, base_dir / item.name)


def apply_update(base_dir: Path | None = None) -> dict:
    base_dir = Path(base_dir) if base_dir is not None else BASE_DIR
    info = check_update()
    if not info.get("update_available"):
        return {**info, "message": "最新版です"}
    zip_url = str(info.get("zip_url", ""))
    if not zip_url:
        raise ValueError("zip_url がありません")
    with tempfile.TemporaryDirectory() as temp_dir:
        zip_path = Path(temp_dir) / "update.zip"
        urllib.request.urlretrieve(zip_url, zip_path)
        # 整合性確認: 不一致なら何も変更せず中止
        verify_sha256(zip_path, info.get("sha256", ""))
        extract_dir = Path(temp_dir) / "extract"
        safe_extract_zip(zip_path, extract_dir)
        roots = [path for path in extract_dir.iterdir() if path.is_dir()]
        files = [path for path in extract_dir.iterdir() if path.is_file()]
        source = roots[0] if len(roots) == 1 and not files else extract_dir
        for required in ("bot.py", "menu.py", "VERSION"):
            if not (source / required).is_file():
                raise ValueError(f"ZIPに {required} がありません。更新を中止しました")
        backup_dir = create_backup(base_dir)
        try:
            for item in source.iterdir():
                if item.name in UPDATE_PRESERVE:
                    continue
                target = base_dir / item.name
                if item.is_dir():
                    shutil.copytree(item, target, dirs_exist_ok=True)
                else:
                    shutil.copy2(item, target)
        except Exception:
            restore_backup(base_dir, backup_dir)
            raise
    return {
        **info,
        "backup": str(backup_dir),
        "message": f"v{info['latest']}へ更新しました（SHA-256確認済み、バックアップ: {backup_dir.name}）。管理画面を再起動してください",
    }


def process_status() -> dict:
    return {
        name: ("running" if process.poll() is None else f"finished ({process.returncode})")
        for name, process in processes.items()
    }


async def test_one_proxy(index: int, proxy_url: str | None) -> dict:
    if not proxy_url:
        return {"account": index + 1, "ok": None, "message": "未設定"}
    started = time.perf_counter()
    try:
        from playwright.async_api import async_playwright

        options = bot_module.parse_proxy_url(proxy_url)
        async with async_playwright() as playwright:
            browser = await playwright.chromium.launch(headless=True, proxy=options)
            try:
                page = await browser.new_page()
                response = await page.goto(
                    "https://api.ipify.org?format=json",
                    wait_until="domcontentloaded",
                    timeout=15_000,
                )
                text = await page.locator("body").inner_text(timeout=5_000)
                ip = json.loads(text).get("ip", "")
                elapsed = round((time.perf_counter() - started) * 1000)
                return {
                    "account": index + 1,
                    "ok": bool(response and response.ok and ip),
                    "ip": ip,
                    "ms": elapsed,
                    "message": "接続OK" if ip else "IPを取得できませんでした",
                }
            finally:
                await browser.close()
    except Exception as exc:
        elapsed = round((time.perf_counter() - started) * 1000)
        return {
            "account": index + 1,
            "ok": False,
            "ms": elapsed,
            "message": f"接続失敗: {exc.__class__.__name__}",
        }


def test_proxies() -> dict:
    config = load_config()
    proxies = config.get("proxies", [])
    results = asyncio.run(
        asyncio.gather(*(test_one_proxy(index, proxy) for index, proxy in enumerate(proxies)))
    )
    return {"ok": True, "results": results}


HTML = r"""<!doctype html>
<html lang="ja"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Mellojoy bot 管理画面</title>
<style>
body{font-family:system-ui,sans-serif;background:linear-gradient(180deg,#1d4ed8,#172554);color:#fff;margin:0;padding:24px}
main{max-width:900px;margin:auto;background:rgba(255,255,255,.08);border-radius:16px;padding:24px}
h1{margin-top:0} label{display:block;font-weight:700;margin:18px 0 6px}
input,textarea{width:100%;box-sizing:border-box;padding:10px;border:1px solid #bbb;border-radius:8px;font:inherit}
textarea{min-height:96px} .grid{display:grid;grid-template-columns:1fr 1fr;gap:12px}
button{border:0;border-radius:9px;padding:12px 18px;margin:18px 8px 0 0;font-weight:700;cursor:pointer;background:#222;color:white}
button.secondary{background:#e8e8ec;color:#222} #message{margin-top:16px;white-space:pre-wrap}
small{color:#666}
</style></head><body><main>
<h1 style="text-align:center">mellojoy PC版 <small id="version"></small></h1><div id="tower" style="background:#2563eb;border-radius:10px;padding:14px;text-align:center;font-weight:800;font-size:20px">12時に見るタブ</div><div id="tower_status" style="margin:12px 0;white-space:pre-line">司令塔 待機中</div>
<p><b>順番: ①事前ログイン → ②スタンバイ開始。</b>ログインはスタート時ではなく、事前に済ませてください。①では12席すべてのChromeが開き、各窓へメールアドレスを自動入力します。コード送信は各アカウントの1窓目だけ行い、その窓でコードを入力してログインすると、認証Cookieだけを同じアカウントの他2窓へ引き継いで自動でログイン状態にします（カートCookieは引き継がないので席は独立したままです）。引き継ぎでログイン状態にならない窓は、個別にコード送信へ切り替わるので、その窓へコードを入力してください。②スタンバイ開始時はログイン処理をしません。ログイン状態を確認するだけで、未ログインの可能性がある席があれば警告表示します（ログイン画面は開かず、コードも送信しません）。パスワードは保存しません（メールコード方式）。プロキシはアカウント単位です（同じアカウントの3窓は同じプロキシ）。</p>
<div id="emails" class="grid"></div>
<label>プロキシURL（1行に1つ、アカウント順）</label>
<textarea id="proxies" placeholder="http://ID:パスワード@ホスト:ポート"></textarea>
<label><input type="checkbox" id="buy_all" style="width:auto"> 絞り込まない（出た商品を全部買う）</label><label>キーワード（1行に1つ）</label>
<textarea id="keywords" placeholder="A040&#10;Z002"></textarea>
<label>除外キーワード（1行に1つ）</label>
<textarea id="exclude_keywords" placeholder="福袋"></textarea>
<div class="grid">
<div><label>1商品の個数</label><input id="quantity" type="number" min="1" max="3"></div>
<div><label>最大種類数</label><input id="max_kinds" type="number" min="1" max="4"></div>
<div><label>在庫監視間隔（秒）</label><input id="poll_seconds" type="number" step="0.1" min="0.1"></div>
<div><label>支払い方法</label><select id="payment_method"><option value="google_pay">Google Pay</option><option value="chrome_autofill">Chromeオートフィル</option><option value="manual">手動</option></select></div>
</div>
<label>カートURL</label><input id="cart_url">
<label>枠取りURL</label><input id="frame_url">
<label>発売時刻</label><input id="release_time">
<div class="grid">
<div><label>並び始め 最初のタブ</label><input id="seat_start" type="time"></div>
<div><label>並び始め 最後のタブ</label><input id="seat_end" type="time"></div>
<div><label>1アカウントのタブ数</label><input id="tabs_per_account" type="number" min="1" max="5"></div>
</div>
<p><small>例: 11:04〜11:17・3タブなら、4アカウント×3タブ＝12タブをその時間帯に均等に並べます。</small></p>
<div>
<button onclick="save()">保存</button>
<button onclick="proxyTest()">プロキシ一括テスト</button>
<button class="secondary" onclick="deleteFailedProxies()">繋がらなかったプロキシを削除</button>
<button onclick="action('test')">動作テスト</button>
<button class="secondary" onclick="checkUpdate()">更新チェック</button>
<button class="secondary" onclick="applyUpdate()">最新版へ更新</button>
<div style="margin-top:18px;font-weight:800">① 事前ログイン（スタート前にやる）</div>
<button onclick="action('pre-login')">事前ログイン（12窓）</button>
<div style="margin-top:18px;font-weight:800">② スタンバイ開始（ログイン確認と警告のみ）</div>
<button onclick="action('run')">スタンバイ開始</button><button class="secondary" onclick="action('stop')">止める</button>
<button onclick="action('run-now')">今すぐスタンバイ開始</button>
<button class="secondary" onclick="loadConfig()">再読み込み</button>
</div>
<div id="message"></div>
<h2>キューモニター</h2>
<div id="queue_summary" style="background:#1f2937;color:white;border-left:6px solid #dc2626;border-radius:12px;padding:10px 14px;margin-bottom:12px;font-size:16px;display:flex;gap:24px;align-items:center;flex-wrap:wrap">キューモニター待機中</div>
<h2>解析</h2>
<div id="analysis"></div>
<button class="secondary" onclick="copyLog()">ログをコピー（枠入り・通過・即通過つき）</button>
<label>ログ</label>
<select id="log_file" onchange="loadLogs()"></select> <button class="secondary" onclick="copyLog()">ログをコピー</button>
<pre id="logs" style="background:#111;color:#eee;padding:14px;border-radius:10px;max-height:420px;overflow:auto;white-space:pre-wrap"></pre>
<p><small>この画面はこのPC内だけで開きます。プロキシURL入りのconfig.jsonは他人へ渡さないでください。</small></p>
</main><script>
const $=id=>document.getElementById(id);
let lastProxyResults=[];
async function loadConfig(){
 const c=await (await fetch('/api/config')).json();
 $('emails').innerHTML=c.emails.map((v,i)=>`<div><label>アカウント${i+1} メールアドレス</label><input class="email" value="${v.replaceAll('"','&quot;')}"></div>`).join('');
 $('buy_all').checked=c.buy_all!==false; $('proxies').value=c.proxies_text; $('keywords').value=c.keywords_text; $('exclude_keywords').value=c.exclude_keywords_text; $('quantity').value=c.quantity_per_product; $('max_kinds').value=c.max_product_kinds; $('poll_seconds').value=c.inventory_poll_seconds; $('payment_method').value=c.payment_method||'google_pay';
 $('cart_url').value=c.cart_url; $('frame_url').value=c.frame_url; $('release_time').value=c.release_time;
 $('seat_start').value=c.seat_start_time; $('seat_end').value=c.seat_end_time; $('tabs_per_account').value=c.tabs_per_account;
}
async function save(){
 const body={emails:[...document.querySelectorAll('.email')].map(x=>x.value),proxies_text:$('proxies').value,buy_all:$('buy_all').checked,keywords_text:$('keywords').value,exclude_keywords_text:$('exclude_keywords').value,quantity_per_product:$('quantity').value,max_product_kinds:$('max_kinds').value,inventory_poll_seconds:$('poll_seconds').value,payment_method:$('payment_method').value,cart_url:$('cart_url').value,frame_url:$('frame_url').value,release_time:$('release_time').value,seat_start_time:$('seat_start').value,seat_end_time:$('seat_end').value,tabs_per_account:$('tabs_per_account').value};
 const r=await (await fetch('/api/save',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)})).json();
 $('message').textContent=r.message; return r.ok;
}
async function proxyTest(){
 if(!await save()) return;
 $('message').textContent='プロキシを一括テスト中...';
 const r=await (await fetch('/api/proxy-test',{method:'POST'})).json();
 lastProxyResults=r.results;
 const lines=$('proxies').value.split('\n');
 const ranked=r.results.map((result,index)=>({result,line:lines[index]||''})).sort((a,b)=>{
   const rank=x=>x.result.ok===true?0:(x.result.ok===null?1:2);
   return rank(a)-rank(b) || ((a.result.ms??999999)-(b.result.ms??999999));
 });
 $('proxies').value=ranked.map(x=>x.line).join('\n');
 await save();
 $('message').textContent='速い順に並べ替えて保存しました。\n'+ranked.map((x,i)=>`${i+1}位: ${x.result.message}${x.result.ip?' / IP '+x.result.ip:''}${x.result.ms?' / '+x.result.ms+'ms':''}`).join('\n');
}
async function deleteFailedProxies(){
 if(!lastProxyResults.length){$('message').textContent='先にプロキシ一括テストを実行してください。';return;}
 const lines=$('proxies').value.split('\n');
 const rankedResults=[...lastProxyResults].sort((a,b)=>{
   const rank=x=>x.ok===true?0:(x.ok===null?1:2);
   return rank(a)-rank(b) || ((a.ms??999999)-(b.ms??999999));
 });
 const kept=lines.filter((line,index)=>rankedResults[index]?.ok!==false);
 while(kept.length<lines.length) kept.push('');
 $('proxies').value=kept.join('\n');
 await save();
 $('message').textContent='繋がらなかったプロキシを削除して保存しました。';
}
async function action(name){
 if(!await save()) return;
 const r=await (await fetch('/api/'+name,{method:'POST'})).json();
 $('message').textContent=r.message;
}
async function checkUpdate(){const r=await (await fetch('/api/update-check')).json();$('message').textContent=r.message||(r.update_available?`新しいバージョン v${r.latest} があります`:`最新版です v${r.version}`);}
async function applyUpdate(){if(!confirm('最新版へ更新しますか？設定・ログイン・ログは保持されます。'))return;$('message').textContent='更新中...';const r=await (await fetch('/api/update-apply',{method:'POST'})).json();$('message').textContent=r.message||r.error||'更新完了';}
async function loadQueueMonitor(){const r=await (await fetch('/api/queue-monitor')).json();
 const order=r.watch_order||[]; const tower=$('tower'); tower.textContent='12時に見るタブ'+(order.length?' '+order.map(x=>x+'席目').join(' → '):''); tower.style.background=order.length?'#16a34a':'#2563eb';
 const remain=r.release?Math.max(0,Math.floor((new Date(r.release)-Date.now())/1000)):null;
 $('tower_status').textContent=`動作中\n開いた席 ${r.opened||0} / ${r.total_seats||12}\n12時まで あと ${remain===null?'-':Math.floor(remain/3600)+':'+String(Math.floor(remain%3600/60)).padStart(2,'0')+':'+String(remain%60).padStart(2,'0')}\nキーワード: ${$('buy_all').checked?'絞り込まない':$('keywords').value} / 1商品 ${$('quantity').value}個\nセッション: 未確認（正常断定しません）${(r.login_warnings&&r.login_warnings.length)?'\n⚠ '+r.login_warnings.join('\n⚠ '):''}`;const summary=r.summary;if(summary){$('queue_summary').innerHTML=`<span style="color:#60a5fa;font-weight:700">🚦 Queue UPDATE</span><span>いま並ぶと <b style="font-size:22px">約${summary.wait_minutes}分</b></span><span>通過予定 <b style="font-size:22px">${summary.estimated_exit||'-'}</b></span><span>開始 ${summary.started_at||'-'}</span><small>基準: ${summary.source||''}</small>`;}}
async function loadAnalysis(){const r=await (await fetch('/api/queue-monitor')).json();const seats=Object.values(r.seats||{}).sort((a,b)=>a.window-b.window||a.account-b.account);$('analysis').innerHTML=seats.length?'<table style="width:100%;background:white;border-collapse:collapse"><tr><th>窓</th><th>枠取り</th><th>通過</th></tr>'+seats.map(x=>`<tr><td style="color:${x.color};font-weight:700">${x.label}</td><td>${x.frame_at||'-'}</td><td>${x.checkout_at||'-'}</td></tr>`).join('')+'</table>':'<p>解析データはまだありません</p>';}
async function copyLog(){const name=$('log_file').value;const r=await (await fetch('/api/log-copy?name='+encodeURIComponent(name))).json();await navigator.clipboard.writeText(r.text);$('message').textContent='ログをコピーしました（席ごとの枠入り・通過・即通過つき）';}
async function loadLogFiles(){const r=await (await fetch('/api/log-files')).json();const current=$('log_file').value;$('log_file').innerHTML=r.files.map(name=>`<option value="${name}">${name}</option>`).join('');if(r.files.includes(current))$('log_file').value=current;}
async function loadLogs(){await loadLogFiles();const name=$('log_file').value;const r=await (await fetch('/api/logs?name='+encodeURIComponent(name))).json();const el=$('logs');const nearBottom=el.scrollTop+el.clientHeight>=el.scrollHeight-40;el.textContent=r.log;if(nearBottom)el.scrollTop=el.scrollHeight;}
fetch('/api/version').then(r=>r.json()).then(r=>$('version').textContent='v'+r.version);
loadConfig();loadLogs();loadQueueMonitor();loadAnalysis();setInterval(loadLogs,5000);setInterval(loadQueueMonitor,2000);setInterval(loadAnalysis,5000);
</script></body></html>"""


class Handler(BaseHTTPRequestHandler):
    def send_json(self, data: dict, status: int = 200) -> None:
        body = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:
        if self.path == "/":
            body = HTML.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        elif self.path == "/api/config":
            self.send_json(public_config())
        elif self.path == "/api/version":
            self.send_json({"version": VERSION})
        elif self.path == "/api/update-check":
            try:
                self.send_json(check_update())
            except Exception as exc:
                self.send_json({"ok": False, "version": VERSION, "message": f"更新確認失敗: {exc}"})
        elif self.path == "/api/queue-monitor":
            self.send_json(queue_monitor())
        elif self.path.startswith("/api/logs"):
            query = parse_qs(urlparse(self.path).query)
            self.send_json({"log": log_tail(name=(query.get("name") or [None])[0])})
        elif self.path.startswith("/api/log-copy"):
            query = parse_qs(urlparse(self.path).query)
            name = (query.get("name") or [None])[0]
            self.send_json({"text": format_log_copy(log_text=log_tail(name=name))})
        elif self.path == "/api/log-files":
            self.send_json({"files": log_files()})
        elif self.path == "/api/status":
            self.send_json(process_status())
        else:
            self.send_json({"ok": False, "message": "not found"}, 404)

    def do_POST(self) -> None:
        try:
            if self.path == "/api/save":
                length = int(self.headers.get("Content-Length", "0"))
                data = json.loads(self.rfile.read(length).decode("utf-8"))
                save_config(data)
                self.send_json({"ok": True, "message": "保存しました"})
            elif self.path == "/api/proxy-test":
                self.send_json(test_proxies())
            elif self.path == "/api/update-apply":
                try:
                    self.send_json(apply_update())
                except Exception as exc:
                    self.send_json({"ok": False, "error": f"更新失敗: {exc}"})
            elif self.path == "/api/test":
                self.send_json(start_process("test", ["--test"]))
            elif self.path in ("/api/pre-login", "/api/login"):
                self.send_json(start_process("login", ["--pre-login"]))
            elif self.path == "/api/run-now":
                self.send_json(start_process("run", ["--start-now"]))
            elif self.path == "/api/run":
                self.send_json(start_process("run", []))
            elif self.path == "/api/stop":
                proc = processes.get("run")
                if proc and proc.poll() is None:
                    proc.terminate()
                    self.send_json({"ok": True, "message": "止めました"})
                else:
                    self.send_json({"ok": True, "message": "動作中のスタンバイはありません"})
            else:
                self.send_json({"ok": False, "message": "not found"}, 404)
        except Exception as exc:
            self.send_json({"ok": False, "message": str(exc)}, 500)

    def log_message(self, format: str, *args: object) -> None:
        return


def main() -> int:
    load_config()
    server = ThreadingHTTPServer((HOST, PORT), Handler)
    url = f"http://{HOST}:{PORT}/"
    print(f"Management screen: {url}")
    print("Close this window to stop the management screen.")
    webbrowser.open(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
