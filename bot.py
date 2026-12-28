#!/usr/bin/env python3
"""Mellojoy launch assistant prototype for Windows Chrome.

This tool opens separate persistent Chrome profiles at configured times,
keeps the checkout page alive with infrequent reloads, opens a configured
cart URL after release, and then stops for manual payment.

It does not store passwords, solve CAPTCHAs, rotate proxies, create
accounts, or submit payment.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import urllib.request
from email.utils import parsedate_to_datetime
import sys
from dataclasses import dataclass, replace
from datetime import datetime, time, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlparse

try:
    from playwright.async_api import BrowserContext, Page, async_playwright
except ImportError:  # Allows --help and schedule tests before setup.
    BrowserContext = Any  # type: ignore[assignment,misc]
    Page = Any  # type: ignore[assignment,misc]
    async_playwright = None  # type: ignore[assignment]


BASE_DIR = Path(__file__).resolve().parent
VERSION = (BASE_DIR / "VERSION").read_text(encoding="utf-8").strip() if (BASE_DIR / "VERSION").exists() else "dev"
PROFILE_ROOT = BASE_DIR / "profiles"
LOG_DIR = BASE_DIR / "logs"
SAFE_PROFILE_NAME = re.compile(r"^[A-Za-z0-9_-]+$")


@dataclass(frozen=True)
class ProfileConfig:
    name: str
    email: str | None = None
    proxy_url: str | None = None
    proxy_server: str | None = None
    proxy_username: str | None = None
    proxy_password: str | None = None
    proxy_username_env: str | None = None
    proxy_password_env: str | None = None


@dataclass(frozen=True)
class SeatConfig:
    name: str
    profile: str
    frame_minutes_before_release: float
    account_index: int = 1
    window_index: int = 1

    @property
    def profile_dir_name(self) -> str:
        # 窓ごとに独立プロファイル（垢1窓1と垢1窓2も分離）。席名は一意性検証済み。
        return self.name

    @property
    def label(self) -> str:
        return f"垢{self.account_index}窓{self.window_index}"

    @property
    def seat_no(self) -> int:
        return (self.window_index - 1) * 4 + self.account_index

    @property
    def color(self) -> str:
        colors = ["#2563eb", "#dc2626", "#059669", "#d97706", "#7c3aed", "#db2777"]
        return colors[(self.account_index - 1) % len(colors)]


@dataclass(frozen=True)
class BotConfig:
    release_time: time
    frame_url: str
    cart_url: str
    cart_open_delay_seconds: float
    refresh_interval_seconds: float
    refresh_stop_before_release_seconds: float
    final_reload_before_release_seconds: float | None
    final_reload_stagger_seconds: float
    profiles: tuple[ProfileConfig, ...]
    seats: tuple[SeatConfig, ...]
    seat_start_time: str | None = None
    seat_end_time: str | None = None
    tabs_per_account: int | None = None
    inventory_watch: bool = True
    inventory_poll_seconds: float = 0.4
    inventory_watch_start_before_seconds: float = 7
    inventory_watch_timeout_seconds: float = 180
    quantity_per_product: int = 3
    max_product_kinds: int = 4
    exclude_keywords: tuple[str, ...] = ()
    keywords: tuple[str, ...] = ()
    buy_all: bool = True
    catalog: dict[str, dict[str, Any]] | None = None
    payment_method: str = "google_pay"


def parse_release_time(value: str) -> time:
    try:
        return datetime.strptime(value, "%H:%M:%S").time()
    except ValueError:
        return datetime.strptime(value, "%H:%M").time()


def load_config(path: Path) -> BotConfig:
    raw = json.loads(path.read_text(encoding="utf-8"))
    proxy_list = raw.get("proxies") or []
    if not isinstance(proxy_list, list):
        raise ValueError("proxies はURLのリストにしてください")
    profiles = tuple(
        ProfileConfig(
            name=str(item["name"]),
            email=item.get("email"),
            proxy_url=(proxy_list[index] if index < len(proxy_list) else item.get("proxy_url")),
            proxy_server=item.get("proxy_server"),
            proxy_username=item.get("proxy_username"),
            proxy_password=item.get("proxy_password"),
            proxy_username_env=item.get("proxy_username_env"),
            proxy_password_env=item.get("proxy_password_env"),
        )
        for index, item in enumerate(raw["profiles"])
    )
    seat_range = raw.get("seat_range") or {}
    if seat_range:
        if seat_range.get("start_time") and seat_range.get("end_time"):
            release_clock = datetime.strptime(str(raw.get("release_time", "12:00:00")), "%H:%M:%S")
            start_clock = datetime.strptime(str(seat_range["start_time"]), "%H:%M")
            end_clock = datetime.strptime(str(seat_range["end_time"]), "%H:%M")
            start_minutes = (release_clock - start_clock).total_seconds() / 60
            end_minutes = (release_clock - end_clock).total_seconds() / 60
        else:
            start_minutes = float(seat_range["start_minutes_before"])
            end_minutes = float(seat_range["end_minutes_before"])
        tabs_per_account = int(seat_range["tabs_per_account"])
        total_seats = len(profiles) * tabs_per_account
        generated = []
        for tab_index in range(tabs_per_account):
            for profile_index, profile in enumerate(profiles):
                order = tab_index * len(profiles) + profile_index
                lead = start_minutes if total_seats == 1 else start_minutes + (end_minutes - start_minutes) * order / (total_seats - 1)
                generated.append(
                    SeatConfig(
                        name=f"{profile.name}-tab{tab_index + 1}",
                        profile=profile.name,
                        frame_minutes_before_release=lead,
                        account_index=profile_index + 1,
                        window_index=tab_index + 1,
                    )
                )
        seats = tuple(generated)
    else:
        profile_order = {profile.name: i + 1 for i, profile in enumerate(profiles)}
        window_counts: dict[str, int] = {}
        explicit = []
        for item in raw["seats"]:
            profile_name = str(item["profile"])
            window_counts[profile_name] = window_counts.get(profile_name, 0) + 1
            explicit.append(
                SeatConfig(
                    name=str(item["name"]),
                    profile=profile_name,
                    frame_minutes_before_release=float(item["frame_minutes_before_release"]),
                    account_index=profile_order.get(profile_name, 1),
                    window_index=window_counts[profile_name],
                )
            )
        seats = tuple(explicit)
    if not profiles:
        raise ValueError("profiles が空です")
    for profile in profiles:
        if not SAFE_PROFILE_NAME.fullmatch(profile.name):
            raise ValueError(f"プロファイル名は英数字・_・- のみにしてください: {profile.name}")
    if len({profile.name for profile in profiles}) != len(profiles):
        raise ValueError("プロファイル名が重複しています")
    for profile in profiles:
        if profile.proxy_url:
            parse_proxy_url(profile.proxy_url)
        if profile.proxy_server:
            parsed = urlparse(profile.proxy_server)
            if parsed.scheme not in {"http", "https", "socks5"} or not parsed.hostname:
                raise ValueError(
                    f"{profile.name} の proxy_server は http://host:port、https://host:port、socks5://host:port の形式にしてください"
                )
            if parsed.username or parsed.password:
                raise ValueError(
                    f"{profile.name} の proxy_server にID・パスワードを埋め込まず、別項目へ書いてください"
                )
    if not seats:
        raise ValueError("seats が空です")
    profile_names = {profile.name for profile in profiles}
    for seat in seats:
        if not SAFE_PROFILE_NAME.fullmatch(seat.name):
            raise ValueError(f"席名は英数字・_・- のみにしてください: {seat.name}")
        if seat.profile not in profile_names:
            raise ValueError(f"席 {seat.name} のプロファイルがありません: {seat.profile}")
    if len({seat.name for seat in seats}) != len(seats):
        raise ValueError("席名が重複しています")

    config = BotConfig(
        release_time=parse_release_time(str(raw.get("release_time", "12:00:00"))),
        frame_url=str(raw["frame_url"]),
        cart_url=str(raw["cart_url"]),
        cart_open_delay_seconds=float(raw.get("cart_open_delay_seconds", 10)),
        refresh_interval_seconds=float(raw.get("refresh_interval_seconds", 480)),
        refresh_stop_before_release_seconds=float(
            raw.get("refresh_stop_before_release_seconds", 30)
        ),
        final_reload_before_release_seconds=(
            None
            if raw.get("final_reload_before_release_seconds") is None
            else float(raw["final_reload_before_release_seconds"])
        ),
        final_reload_stagger_seconds=float(raw.get("final_reload_stagger_seconds", 5)),
        profiles=profiles,
        seats=seats,
        seat_start_time=(str(seat_range.get("start_time")) if seat_range.get("start_time") else None),
        seat_end_time=(str(seat_range.get("end_time")) if seat_range.get("end_time") else None),
        tabs_per_account=(int(seat_range["tabs_per_account"]) if seat_range else None),
        inventory_watch=bool(raw.get("inventory_watch", True)),
        inventory_poll_seconds=float(raw.get("inventory_poll_seconds", 0.4)),
        inventory_watch_start_before_seconds=float(raw.get("inventory_watch_start_before_seconds", 7)),
        inventory_watch_timeout_seconds=float(raw.get("inventory_watch_timeout_seconds", 180)),
        quantity_per_product=int(raw.get("quantity_per_product", 3)),
        max_product_kinds=int(raw.get("max_product_kinds", 4)),
        exclude_keywords=tuple(str(x) for x in raw.get("exclude_keywords", [])),
        keywords=tuple(str(x) for x in raw.get("keywords", [])),
        buy_all=bool(raw.get("buy_all", True)),
        catalog=dict(raw.get("catalog", {})),
        payment_method=str(raw.get("payment_method", "google_pay")),
    )
    for label, url in (("frame_url", config.frame_url), ("cart_url", config.cart_url)):
        if not url.startswith("https://www.mellojoyjapan.com/"):
            raise ValueError(f"{label} は Mellojoy 公式ストアのURLにしてください")
    if config.refresh_interval_seconds < 60:
        raise ValueError("refresh_interval_seconds は60秒以上にしてください")
    return config


def next_release_datetime(release_time: time, now: datetime | None = None) -> datetime:
    now = now or datetime.now()
    release = datetime.combine(now.date(), release_time)
    # 12時を過ぎたら翌日扱い
    if now > release:
        release += timedelta(days=1)
    return release


def frame_datetime(release: datetime, minutes_before: float) -> datetime:
    return release - timedelta(minutes=minutes_before)


class Logger:
    def __init__(self) -> None:
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        self.path = LOG_DIR / f"run-{stamp}.log"

    def log(self, profile: str, message: str) -> None:
        line = f"{datetime.now().strftime('%H:%M:%S.%f')[:-3]} INFO [{profile}] {message}"
        print(line, flush=True)
        with self.path.open("a", encoding="utf-8") as handle:
            handle.write(line + "\n")


def estimate_clock_offset_seconds() -> float | None:
    """Positive means store/server time is ahead of this PC."""
    try:
        request = urllib.request.Request(
            "https://www.mellojoyjapan.com/", method="HEAD", headers={"User-Agent": "Mozilla/5.0"}
        )
        started = datetime.now().astimezone()
        with urllib.request.urlopen(request, timeout=5) as response:
            date_header = response.headers.get("Date")
        finished = datetime.now().astimezone()
        if not date_header:
            return None
        server_time = parsedate_to_datetime(date_header)
        midpoint = started + (finished - started) / 2
        return (server_time - midpoint).total_seconds()
    except Exception:
        return None


class ConfigState:
    """Reloads cart settings while seats are already running."""

    def __init__(self, path: Path, config: BotConfig, logger: Logger):
        self.path = path
        self.config = config
        self.logger = logger
        self.mtime_ns = path.stat().st_mtime_ns

    def refresh(self) -> BotConfig:
        try:
            mtime_ns = self.path.stat().st_mtime_ns
            if mtime_ns == self.mtime_ns:
                return self.config
            loaded = load_config(self.path)
        except Exception as exc:
            self.logger.log("config", f"reload failed; keeping previous settings: {exc}")
            return self.config
        self.mtime_ns = mtime_ns
        # Browser/profile/proxy/seat timing cannot change after launch.
        self.config = replace(
            self.config,
            cart_url=loaded.cart_url,
            cart_open_delay_seconds=loaded.cart_open_delay_seconds,
            keywords=loaded.keywords,
            buy_all=loaded.buy_all,
            catalog=loaded.catalog,
            inventory_watch=loaded.inventory_watch,
            inventory_poll_seconds=loaded.inventory_poll_seconds,
            quantity_per_product=loaded.quantity_per_product,
            max_product_kinds=loaded.max_product_kinds,
            exclude_keywords=loaded.exclude_keywords,
            payment_method=loaded.payment_method,
        )
        self.logger.log(
            "config",
            f"reloaded keywords={list(self.config.keywords)} cart_url={self.config.cart_url}",
        )
        return self.config


def cart_url_for(config: BotConfig, logger: Logger, seat_name: str) -> str:
    if not config.keywords:
        return config.cart_url
    catalog = config.catalog or {}
    parts = []
    missing = []
    for keyword in config.keywords:
        item = catalog.get(keyword)
        if not item or not item.get("variant_id"):
            missing.append(keyword)
            continue
        quantity = int(item.get("quantity", 3))
        parts.append(f"{item['variant_id']}:{quantity}")
    if missing:
        logger.log(seat_name, f"catalog missing keywords={missing}; using cart_url")
        return config.cart_url
    return "https://www.mellojoyjapan.com/cart/" + ",".join(parts)


async def sleep_until(target: datetime) -> None:
    while True:
        remaining = (target - datetime.now()).total_seconds()
        if remaining <= 0:
            return
        await asyncio.sleep(min(remaining, 1.0))


async def page_state(page: Page) -> str:
    try:
        title = await page.title()
        text = await page.locator("body").inner_text(timeout=3000)
    except Exception as exc:  # Page may be navigating.
        return f"state-unavailable: {exc.__class__.__name__}"

    compact = " ".join(text.split())
    markers = []
    for label, words in (
        ("queue", ("間もなくチェックアウト", "お待ちください", "待機")),
        ("checkout", ("チェックアウト", "お支払い", "配送先")),
        ("sold-out", ("売り切れ", "在庫がありません", "sold out")),
        ("captcha", ("captcha", "私はロボットではありません")),
    ):
        if any(word.lower() in compact.lower() for word in words):
            markers.append(label)
    wait_match = re.search(r"(?:約\s*)?(\d+)\s*分", compact)
    wait_text = ""
    if "queue" in markers and wait_match:
        wait_minutes = int(wait_match.group(1))
        exit_at = datetime.now() + timedelta(minutes=wait_minutes)
        wait_text = f" wait={wait_minutes}min estimated_exit={exit_at:%H:%M:%S}"
    elif "checkout" in markers:
        wait_text = " estimated_exit=passed"
    return f"title={title!r} markers={','.join(markers) or 'none'}{wait_text} url={page.url}"


async def navigate(page: Page, url: str, logger: Logger, profile: str, label: str) -> None:
    logger.log(profile, f"{label}: navigating")
    try:
        await page.goto(url, wait_until="domcontentloaded", timeout=60_000)
    except Exception as exc:
        logger.log(profile, f"{label}: navigation error: {exc}")
    await asyncio.sleep(2)
    logger.log(profile, f"{label}: {await page_state(page)}")


class InventoryWatcher:
    def __init__(self, config_state: ConfigState, release: datetime, logger: Logger):
        self.config_state = config_state
        self.release = release
        self.logger = logger
        self.ready = asyncio.Event()
        self.cart_url: str | None = None
        self.products: list[dict[str, Any]] = []
        self.context: BrowserContext | None = None

    async def fetch_products(self) -> list[dict[str, Any]]:
        if self.context is not None:
            page = next((page for page in self.context.pages if not page.is_closed()), None)
            if page is None:
                page = await self.context.new_page()
                await page.goto("https://www.mellojoyjapan.com/", wait_until="domcontentloaded", timeout=30_000)
            data = await page.evaluate(
                """async () => {
                    const response = await fetch('/products.json?limit=250', {headers: {'Accept': 'application/json'}});
                    if (!response.ok) throw new Error('products.json ' + response.status);
                    return await response.json();
                }"""
            )
            return list(data.get("products", []))
        return await asyncio.to_thread(fetch_products)

    async def run(self) -> None:
        config = self.config_state.refresh()
        if not config.inventory_watch:
            self.ready.set()
            return
        start_at = self.release - timedelta(seconds=config.inventory_watch_start_before_seconds)
        await sleep_until(start_at)
        config = self.config_state.refresh()
        self.logger.log("inventory", f"watch started poll={config.inventory_poll_seconds}s keywords={list(config.keywords)}")
        baseline: set[str] | None = None
        attempts = 0
        deadline = self.release + timedelta(seconds=config.inventory_watch_timeout_seconds)
        while datetime.now() < deadline:
            attempts += 1
            try:
                products = await self.fetch_products()
            except Exception as exc:
                self.logger.log("inventory", f"fetch failed attempt={attempts}: {exc.__class__.__name__}")
                await asyncio.sleep(config.inventory_poll_seconds)
                continue
            available = available_variants(products)
            available_ids = {str(item["variant_id"]) for item in available}
            if baseline is None:
                baseline = available_ids
                self.logger.log("inventory", f"baseline available={len(baseline)}")
            newly = [item for item in available if str(item["variant_id"]) not in baseline]
            # If started after the drop, accept currently available targets shortly after release.
            candidates = newly or (available if datetime.now() >= self.release + timedelta(seconds=2) else [])
            selected = select_products(candidates, config)
            if selected:
                self.products = selected
                self.cart_url = "https://www.mellojoyjapan.com/cart/" + ",".join(
                    f"{item['variant_id']}:{config.quantity_per_product}" for item in selected
                )
                elapsed = (datetime.now() - self.release).total_seconds()
                self.logger.log("inventory", f"stock found attempts={attempts} elapsed={elapsed:+.1f}s selected={len(selected)}")
                for item in selected:
                    self.logger.log("inventory", f"selected: {item['title']} / {item['variant_title']} / {item['variant_id']}")
                self.ready.set()
                return
            await asyncio.sleep(config.inventory_poll_seconds)
        self.logger.log("inventory", "watch timed out; seats will use configured cart_url")
        self.ready.set()


def fetch_products() -> list[dict[str, Any]]:
    request = urllib.request.Request(
        "https://www.mellojoyjapan.com/products.json?limit=250",
        headers={"User-Agent": "Mozilla/5.0", "Accept": "application/json"},
    )
    with urllib.request.urlopen(request, timeout=5) as response:
        data = json.loads(response.read().decode("utf-8"))
    return list(data.get("products", []))


def available_variants(products: list[dict[str, Any]]) -> list[dict[str, Any]]:
    result = []
    for product in products:
        for variant in product.get("variants", []):
            if variant.get("available"):
                result.append(
                    {
                        "title": str(product.get("title", "")),
                        "variant_title": str(variant.get("title", "")),
                        "variant_id": variant.get("id"),
                        "price": variant.get("price"),
                    }
                )
    return result


def select_products(candidates: list[dict[str, Any]], config: BotConfig) -> list[dict[str, Any]]:
    def excluded(item: dict[str, Any]) -> bool:
        text = f"{item['title']} {item['variant_title']}".lower()
        return any(word.lower() in text for word in config.exclude_keywords if word)

    candidates = [item for item in candidates if not excluded(item)]
    if config.buy_all or not config.keywords:
        return candidates[: config.max_product_kinds]
    selected: list[dict[str, Any]] = []
    used: set[str] = set()
    for keyword in config.keywords:
        for item in candidates:
            text = f"{item['title']} {item['variant_title']}".lower()
            variant_id = str(item["variant_id"])
            if keyword.lower() in text and variant_id not in used:
                selected.append(item)
                used.add(variant_id)
                break
        if len(selected) >= config.max_product_kinds:
            break
    return selected


async def select_address_and_card(page: Page, logger: Logger, seat_name: str, payment_method: str = "google_pay") -> None:
    """Select saved address/card payment when choices are visible; never pay."""
    try:
        await page.wait_for_timeout(3000)
        labels = page.locator("label")
        count = await labels.count()
        card_clicked = False
        address_clicked = False
        for index in range(min(count, 80)):
            label = labels.nth(index)
            try:
                text = " ".join((await label.inner_text(timeout=1000)).split())
            except Exception:
                continue
            lower = text.lower()
            is_card = any(word in lower for word in ("credit/debit", "credit card", "debit card", "カード払い", "クレジットカード"))
            if is_card and not card_clicked:
                try:
                    await label.click(timeout=3000)
                    card_clicked = True
                    logger.log(seat_name, "card payment selected")
                except Exception:
                    pass
                continue
            # Saved-address choices usually contain a postal code or prefecture.
            looks_like_address = bool(re.search(r"\d{3}-?\d{4}", text)) or any(
                word in text for word in ("都", "道", "府", "県", "市", "区", "町", "村")
            )
            if looks_like_address and not address_clicked and not is_card:
                try:
                    await label.click(timeout=3000)
                    address_clicked = True
                    logger.log(seat_name, "saved address selected")
                except Exception:
                    pass
        if not address_clicked:
            logger.log(seat_name, "no address choice found (normal if only one address)")
        if not card_clicked:
            logger.log(seat_name, "no card-payment choice found (normal if card is the only method)")
        if payment_method == "google_pay":
            clicked = await page.evaluate("""() => {
                const els = [...document.querySelectorAll('button,a,[role=button]')];
                const el = els.find(e => /google pay|g pay/i.test((e.innerText||'') + ' ' + (e.getAttribute('aria-label')||'')));
                if (el) { el.click(); return true; }
                return false;
            }""")
            logger.log(seat_name, "Google Pay clicked; confirm in Google Pay sheet" if clicked else "Google Pay button not found")
        elif payment_method == "chrome_autofill":
            # Focus the card-number field so Chrome shows saved-card autofill.
            # The user selects the card/CVC; no card data is stored by this bot.
            focused = False
            for frame in page.frames:
                try:
                    focused = await frame.evaluate("""() => {
                        const inputs = [...document.querySelectorAll('input')];
                        const el = inputs.find(i => /card|cc-number|カード番号/i.test((i.name||'')+' '+(i.id||'')+' '+(i.autocomplete||'')+' '+(i.placeholder||'')+' '+(i.getAttribute('aria-label')||'')));
                        if (el) { el.focus(); el.click(); return true; }
                        return false;
                    }""")
                except Exception:
                    focused = False
                if focused:
                    break
            logger.log(seat_name, "Chrome autofill opened; select saved card manually" if focused else "card number field not found for autofill")
        logger.log(seat_name, "stopped before payment; press pay manually")
    except Exception as exc:
        logger.log(seat_name, f"address/card selection skipped: {exc.__class__.__name__}")


QUEUE_MONITOR_PATH = BASE_DIR / "logs" / "queue-monitor.json"
_queue_monitor_lock = asyncio.Lock()
_queue_monitor_data: dict[str, Any] = {"updated_at": None, "started_at": None, "seats": {}}


async def update_queue_monitor(seat: SeatConfig, snapshot: dict[str, Any], release: datetime, frame_at: datetime | None = None) -> None:
    async with _queue_monitor_lock:
        exit_at = snapshot.get("estimated_exit")
        diff_seconds = None
        judgment = "確認中"
        if snapshot.get("state") == "checkout":
            judgment = "抜け済み"
        elif exit_at:
            diff_seconds = int((exit_at - release).total_seconds())
            if diff_seconds < -60:
                judgment = "早い"
            elif diff_seconds <= 180:
                judgment = "適正"
            else:
                judgment = "遅い"
        _queue_monitor_data["updated_at"] = datetime.now().isoformat(timespec="seconds")
        if _queue_monitor_data.get("started_at") is None:
            _queue_monitor_data["started_at"] = datetime.now().strftime("%H:%M:%S")
        _queue_monitor_data["release"] = release.isoformat(timespec="seconds")
        _queue_monitor_data["seats"][seat.label] = {
            "label": seat.label,
            "account": seat.account_index,
            "window": seat.window_index,
            "color": seat.color,
            "state": snapshot.get("state", "unknown"),
            "wait_minutes": snapshot.get("wait_minutes"),
            "estimated_exit": exit_at.strftime("%H:%M:%S") if exit_at else None,
            "diff_seconds": diff_seconds,
            "judgment": judgment,
            "updated_at": datetime.now().strftime("%H:%M:%S"),
            "frame_at": frame_at.strftime("%H:%M:%S") if frame_at else _queue_monitor_data["seats"].get(seat.label, {}).get("frame_at"),
            "checkout_at": _queue_monitor_data["seats"].get(seat.label, {}).get("checkout_at"),
            "seat_no": seat.seat_no,
            "health": snapshot.get("health", "unconfirmed"),
            "abnormal_history": _queue_monitor_data["seats"].get(seat.label, {}).get("abnormal_history", []),
        }
        if snapshot.get("abnormal_reason"):
            hist = _queue_monitor_data["seats"][seat.label]["abnormal_history"]
            if not hist or hist[-1].get("reason") != snapshot["abnormal_reason"]:
                hist.append({"at": datetime.now().strftime("%H:%M:%S"), "reason": snapshot["abnormal_reason"]})
        ready_seats = sorted([v["seat_no"] for v in _queue_monitor_data["seats"].values() if v["state"] in ("checkout", "cart") and datetime.now() >= release])
        _queue_monitor_data["watch_order"] = ready_seats
        _queue_monitor_data["opened"] = len(_queue_monitor_data["seats"])
        _queue_monitor_data["total_seats"] = 12
        if snapshot.get("state") == "checkout" and not _queue_monitor_data["seats"][seat.label].get("checkout_at"):
            _queue_monitor_data["seats"][seat.label]["checkout_at"] = datetime.now().strftime("%H:%M:%S")
        queue_seats = [item for item in _queue_monitor_data["seats"].values() if item["state"] == "queue" and item["wait_minutes"] is not None]
        if queue_seats:
            latest = max(queue_seats, key=lambda item: item["updated_at"])
            _queue_monitor_data["summary"] = {
                "wait_minutes": latest["wait_minutes"],
                "estimated_exit": latest["estimated_exit"],
                "started_at": _queue_monitor_data.get("started_at"),
                "source": latest["label"],
            }
        QUEUE_MONITOR_PATH.parent.mkdir(parents=True, exist_ok=True)
        temp_path = QUEUE_MONITOR_PATH.with_suffix(".tmp")
        temp_path.write_text(json.dumps(_queue_monitor_data, ensure_ascii=False, indent=2), encoding="utf-8")
        temp_path.replace(QUEUE_MONITOR_PATH)


async def queue_snapshot(page: Page) -> dict[str, Any]:
    try:
        text = await page.locator("body").inner_text(timeout=3000)
    except Exception:
        return {"state": "unknown"}
    compact = " ".join(text.split())
    if any(word in compact for word in ("間もなくチェックアウト", "お待ちください", "待機")):
        match = re.search(r"(?:約\s*)?(\d+)\s*分", compact)
        wait = int(match.group(1)) if match else None
        return {
            "state": "queue",
            "wait_minutes": wait,
            "estimated_exit": datetime.now() + timedelta(minutes=wait) if wait is not None else None,
        }
    if any(word in compact for word in ("チェックアウト", "お支払い", "配送先")):
        return {"state": "checkout", "wait_minutes": 0, "estimated_exit": datetime.now(), "health": "unconfirmed"}
    abnormal = None
    if any(word in compact for word in ("セッションの有効期限", "再度ログイン", "認証エラー", "ログインしてください")):
        abnormal = "認証エラー文言を検知"
    return {"state": "unknown", "health": "abnormal" if abnormal else "unconfirmed", "abnormal_reason": abnormal}


def queue_overlay_text(snapshot: dict[str, Any] | None, release: datetime | None) -> str:
    if not snapshot:
        return ""
    if snapshot.get("state") == "checkout":
        return "決済画面"
    if snapshot.get("state") != "queue":
        return "キュー確認中"
    wait = snapshot.get("wait_minutes")
    exit_at = snapshot.get("estimated_exit")
    if wait is None or exit_at is None:
        return "順番待ち"
    judgment = ""
    if release:
        diff = (exit_at - release).total_seconds()
        judgment = " / 早い" if diff < -60 else " / 適正" if diff <= 180 else " / 遅い"
    return f"待ち約{wait}分 / 通過{exit_at:%H:%M}{judgment}"


async def apply_seat_label(page: Page, seat: SeatConfig, snapshot: dict[str, Any] | None = None, release: datetime | None = None) -> None:
    ready = bool(release and datetime.now() >= release and snapshot and snapshot.get("state") in ("checkout", "cart"))
    try:
        await page.evaluate(
            """({seatNo, ready, queueText}) => {
                const apply = () => {
                    let el = document.getElementById('mellojoy-seat-label');
                    if (!el) { el = document.createElement('div'); el.id='mellojoy-seat-label'; document.documentElement.appendChild(el); }
                    el.innerHTML = `<div>${seatNo}席目</div><small>このまま開いておいてください（触らないでください）</small>` + (queueText ? `<small>${queueText}</small>` : '');
                    el.style.cssText = ready
                      ? 'position:fixed;top:0;left:0;right:0;height:54px;z-index:2147483647;background:#16a34a;color:#fff;display:flex;align-items:center;justify-content:center;gap:12px;font:700 20px sans-serif;pointer-events:none'
                      : 'position:fixed;inset:0;z-index:2147483647;background:linear-gradient(180deg,#1d4ed8,#172554);color:#fff;display:flex;flex-direction:column;align-items:center;justify-content:center;gap:14px;font:700 34px sans-serif;pointer-events:none;text-align:center';
                    el.querySelectorAll('small').forEach(x=>x.style.cssText='font-size:14px;font-weight:600;opacity:.9');
                };
                apply();
                if (!window.__mellojoyLabelTimer) window.__mellojoyLabelTimer = setInterval(apply, 1000);
            }""",
            {"seatNo": seat.seat_no, "ready": ready, "queueText": queue_overlay_text(snapshot, release) if snapshot else ""},
        )
    except Exception:
        pass


async def create_seat_window(context: BrowserContext, seat: SeatConfig, seat_index: int, total_seats: int, accounts: int) -> Page:
    # 席ごとに独立プロファイル（独立コンテキスト）なので、その窓のページをそのまま使う
    page = context.pages[0] if context.pages else await context.new_page()
    # Tile 4 accounts x 3 windows in row-major order: 垢1窓1 垢2窓1 ... / 垢1窓2 ...
    try:
        screen = await page.evaluate("() => ({width: screen.availWidth, height: screen.availHeight})")
        cols = max(1, accounts)
        rows = max(1, (total_seats + cols - 1) // cols)
        width = max(320, int(screen["width"]) // cols)
        height = max(240, int(screen["height"]) // rows)
        left = (seat_index % cols) * width
        top = (seat_index // cols) * height
        session = await context.new_cdp_session(page)
        window = await session.send("Browser.getWindowForTarget")
        await session.send(
            "Browser.setWindowBounds",
            {"windowId": window["windowId"], "bounds": {"left": left, "top": top, "width": width, "height": height, "windowState": "normal"}},
        )
    except Exception:
        pass
    return page


async def add_to_cart_no_navigate(page: Page, watcher: InventoryWatcher, config: BotConfig, logger: Logger, seat: SeatConfig) -> None:
    """サイトへ戻らず、現在の画面のままカート追加する（再キュー回避）。支払いは押さない。"""
    items = [{"id": item["variant_id"], "quantity": config.quantity_per_product} for item in watcher.products[: config.max_product_kinds]]
    if not items:
        logger.log(seat.label, "cart add skipped: no selected products (未確認)")
        return
    try:
        result = await page.evaluate("""async (items) => {
            const res = await fetch('/cart/add.js', {method:'POST', credentials:'include', headers:{'Content-Type':'application/json'}, body: JSON.stringify({items})});
            return {ok: res.ok, status: res.status};
        }""", items)
        logger.log(seat.label, f"cart add (no navigate) ok={result.get('ok')} status={result.get('status')}")
        await page.reload(wait_until="domcontentloaded", timeout=60_000)
    except Exception as exc:
        logger.log(seat.label, f"cart add error: {exc.__class__.__name__}")


_seat_schedule: dict[int, datetime] = {}
_opened_seats: set[int] = set()

def reschedule_seats(eta_minutes: float, release: datetime, total: int) -> None:
    center = release - timedelta(minutes=eta_minutes)
    spread = timedelta(minutes=13)
    for i in range(total):
        if i in _opened_seats:
            continue
        at = center if total == 1 else center - spread/2 + spread * i/(total-1)
        if at < datetime.now() + timedelta(seconds=5):
            at = datetime.now() + timedelta(seconds=5 + i*10)
        _seat_schedule[i] = at

async def eta_probe(config: BotConfig, release: datetime, logger: Logger) -> None:
    while datetime.now() < release:
        try:
            def _fetch():
                req = urllib.request.Request(config.frame_url, headers={"User-Agent": "Mozilla/5.0"})
                with urllib.request.urlopen(req, timeout=10) as r:
                    return r.read().decode("utf-8", "ignore")
            html = await asyncio.to_thread(_fetch)
            m = re.search(r'queueEtaSeconds"?\s*[:=]\s*(\d+(?:\.\d+)?)', html) or re.search(r'約\s*(\d+)\s*分', html)
            if m and ("queue" in html.lower() or "お待ちください" in html or "順番待ち" in html):
                eta = float(m.group(1)) / 60 if "queueEtaSeconds" in html else float(m.group(1))
                reschedule_seats(eta, release, len(config.seats))
                logger.log("eta", f"並び検知 ETA約{eta:.0f}分 → 席時刻再計算 center={release - timedelta(minutes=eta):%H:%M:%S}")
        except Exception:
            pass
        await asyncio.sleep(60)

async def run_seat(
    context: BrowserContext,
    seat: SeatConfig,
    seat_index: int,
    config: BotConfig,
    release: datetime,
    logger: Logger,
    config_state: ConfigState,
    inventory_watcher: InventoryWatcher,
) -> None:
    frame_at = frame_datetime(release, seat.frame_minutes_before_release)
    cart_at = release + timedelta(seconds=config.cart_open_delay_seconds)
    refresh_stop = release - timedelta(
        seconds=config.refresh_stop_before_release_seconds
    )

    logger.log(
        seat.label,
        f"scheduled frame={frame_at:%H:%M:%S} cart={cart_at:%H:%M:%S}",
    )
    _seat_schedule.setdefault(seat_index, frame_at)
    while datetime.now() < _seat_schedule[seat_index]:
        await asyncio.sleep(min(5, max(0.1, (_seat_schedule[seat_index] - datetime.now()).total_seconds())))
    frame_at = _seat_schedule[seat_index]
    _opened_seats.add(seat_index)
    page = await create_seat_window(context, seat, seat_index, len(config.seats), len(config.profiles))
    await navigate(page, config.frame_url, logger, seat.label, "frame")
    await apply_seat_label(page, seat)
    snapshot = await queue_snapshot(page)
    await update_queue_monitor(seat, snapshot, release, frame_at)
    await apply_seat_label(page, seat, snapshot, release)

    next_refresh = datetime.now() + timedelta(seconds=config.refresh_interval_seconds)
    next_state_log = datetime.now() + timedelta(seconds=15)
    while datetime.now() < refresh_stop:
        wake_at = min(next_refresh, next_state_log, refresh_stop)
        await sleep_until(wake_at)
        if datetime.now() >= refresh_stop:
            break
        if datetime.now() >= next_state_log and datetime.now() < next_refresh:
            logger.log(seat.label, f"state: {await page_state(page)}")
            next_state_log = datetime.now() + timedelta(seconds=15)
            continue
        logger.log(seat.label, "maintenance reload")
        try:
            await page.reload(wait_until="domcontentloaded", timeout=60_000)
        except Exception as exc:
            logger.log(seat.label, f"reload error: {exc}")
        await asyncio.sleep(2)
        await apply_seat_label(page, seat)
        logger.log(seat.label, f"after reload: {await page_state(page)}")
        next_refresh = datetime.now() + timedelta(
            seconds=config.refresh_interval_seconds
        )
        next_state_log = datetime.now() + timedelta(seconds=15)

    logger.log(seat.label, "maintenance refresh stopped")
    if config.final_reload_before_release_seconds is not None:
        final_reload_at = release - timedelta(
            seconds=config.final_reload_before_release_seconds
        ) + timedelta(seconds=config.final_reload_stagger_seconds * seat_index)
        if final_reload_at < cart_at:
            await sleep_until(final_reload_at)
            state_before = await page_state(page)
            if "markers=queue" in state_before or ",queue" in state_before:
                logger.log(seat.label, f"final reload skipped (queue): {state_before}")
                logger.log(seat.label, "waiting for cart step")
                await inventory_watcher.ready.wait()
                latest = config_state.refresh()
                await add_to_cart_no_navigate(page, inventory_watcher, latest, logger, seat)
                await apply_seat_label(page, seat, await queue_snapshot(page), release)
                await select_address_and_card(page, logger, seat.label, config.payment_method)
                logger.log(seat.label, "ready for manual checkout/payment")
                return
            logger.log(seat.label, "final reload")
            try:
                await page.reload(wait_until="domcontentloaded", timeout=60_000)
            except Exception as exc:
                logger.log(seat.label, f"final reload error: {exc}")
            await asyncio.sleep(2)
            logger.log(seat.label, f"after final reload: {await page_state(page)}")
    logger.log(seat.label, "waiting for cart step")
    await inventory_watcher.ready.wait()
    latest = config_state.refresh()
    await add_to_cart_no_navigate(page, inventory_watcher, latest, logger, seat)
    await apply_seat_label(page, seat, await queue_snapshot(page), release)
    await select_address_and_card(page, logger, seat.label, config.payment_method)
    logger.log(seat.label, "ready for manual checkout/payment")


def parse_proxy_url(value: str) -> dict[str, str]:
    text = value.strip()
    if not text:
        raise ValueError("プロキシURLが空です")
    if "://" not in text:
        parts = text.split(":")
        if len(parts) == 4 and "@" not in text:
            host, port, username, password = parts
            text = f"http://{username}:{password}@{host}:{port}"
        elif "@" in text:
            text = f"http://{text}"
        else:
            text = f"http://{text}"
    parsed = urlparse(text)
    if parsed.scheme not in {"http", "https", "socks5"} or not parsed.hostname or not parsed.port:
        raise ValueError(
            "プロキシは http://ID:パスワード@ホスト:ポート、socks5://ID:パスワード@ホスト:ポート、ホスト:ポート:ID:パスワード のいずれかで貼ってください"
        )
    options = {"server": f"{parsed.scheme}://{parsed.hostname}:{parsed.port}"}
    if parsed.username:
        options["username"] = unquote(parsed.username)
    if parsed.password:
        options["password"] = unquote(parsed.password)
    return options


def proxy_options(profile: ProfileConfig) -> dict[str, str] | None:
    if profile.proxy_url:
        return parse_proxy_url(profile.proxy_url)
    if not profile.proxy_server:
        return None
    username = profile.proxy_username
    password = profile.proxy_password
    if profile.proxy_username_env:
        username = os.environ.get(profile.proxy_username_env)
    if profile.proxy_password_env:
        password = os.environ.get(profile.proxy_password_env)
    options = {"server": profile.proxy_server}
    if username:
        options["username"] = username
    if password:
        options["password"] = password
    return options


async def launch_context(playwright: Any, profile: ProfileConfig, seat: SeatConfig | None = None) -> BrowserContext:
    # プロキシはアカウント単位（profile）、プロファイルは窓単位（seat）で分離
    profile_dir = PROFILE_ROOT / (seat.profile_dir_name if seat else profile.name)
    profile_dir.mkdir(parents=True, exist_ok=True)
    return await playwright.chromium.launch_persistent_context(
        user_data_dir=str(profile_dir),
        channel="chrome",
        headless=False,
        viewport=None,
        args=["--start-maximized"],
        proxy=proxy_options(profile),
    )



# --- ログイン補助（メールコード方式） ---
# 認証Cookieだけを同アカウントの他窓へ引き継ぐ。カート系は席独立のため絶対にコピーしない。
_CART_COOKIE_NAMES = {"cart", "cart_currency", "cart_sig", "cart_ts", "checkout", "checkout_token"}
_TRACKING_COOKIE_PREFIXES = ("_shopify_y", "_shopify_s", "_shopify_sa", "_landing_page", "_orig_referrer", "_s", "_y")
_AUTH_COOKIE_HINTS = ("session", "auth", "customer", "login", "secure_customer", "__secure-")

def is_auth_cookie(cookie: dict[str, Any]) -> bool:
    name = str(cookie.get("name", ""))
    lower = name.lower()
    domain = str(cookie.get("domain", "")).lower().lstrip(".")
    if not (domain.endswith("mellojoyjapan.com") or domain.endswith("shopify.com") or domain.endswith("myshopify.com")):
        return False
    if lower in _CART_COOKIE_NAMES or lower.startswith("cart") or "checkout" in lower:
        return False
    if any(lower == prefix or lower.startswith(prefix + "_") for prefix in _TRACKING_COOKIE_PREFIXES):
        return False
    return any(hint in lower for hint in _AUTH_COOKIE_HINTS)

def filter_auth_cookies(cookies: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """add_cookies用に認証Cookieだけを整形する。値はログ・ファイルに出さない。"""
    result = []
    for cookie in cookies:
        if not is_auth_cookie(cookie):
            continue
        item: dict[str, Any] = {
            "name": cookie["name"],
            "value": cookie["value"],
            "domain": cookie["domain"],
            "path": cookie.get("path") or "/",
        }
        if cookie.get("expires") and float(cookie["expires"]) > 0:
            item["expires"] = float(cookie["expires"])
        if cookie.get("httpOnly") is not None:
            item["httpOnly"] = bool(cookie["httpOnly"])
        if cookie.get("secure") is not None:
            item["secure"] = bool(cookie["secure"])
        if cookie.get("sameSite") in ("Strict", "Lax", "None"):
            item["sameSite"] = cookie["sameSite"]
        result.append(item)
    return result

def seats_by_account(config: BotConfig) -> dict[str, list[SeatConfig]]:
    grouped: dict[str, list[SeatConfig]] = {}
    for seat in config.seats:
        grouped.setdefault(seat.profile, []).append(seat)
    for seats in grouped.values():
        seats.sort(key=lambda seat: seat.window_index)
    return grouped

async def fill_login_email(page: Page, email: str | None) -> bool:
    if not email:
        return False
    selectors = (
        'input[type="email"]',
        'input[autocomplete="email"]',
        'input[name*="email" i]',
        'input[id*="email" i]',
        'input[placeholder*="メール"]',
        'input[placeholder*="email" i]',
    )
    for selector in selectors:
        try:
            field = page.locator(selector).first
            if await field.count() and await field.is_visible():
                await field.fill(email, timeout=5000)
                return True
        except Exception:
            continue
    return False

async def submit_login_email(page: Page) -> bool:
    try:
        return bool(await page.evaluate("""() => {
            const els = [...document.querySelectorAll('button, input[type="submit"], [role="button"]')];
            const label = e => ((e.innerText || e.value || '') + ' ' + (e.getAttribute('aria-label') || '')).trim();
            const el = els.find(e => /continue|log ?in|sign ?in|ログイン|続ける|コードを送信|送信する/i.test(label(e)) && !e.disabled)
                || els.find(e => e.type === 'submit' && !e.disabled);
            if (!el) return false;
            el.click();
            return true;
        }"""))
    except Exception:
        return False

async def is_logged_in(page: Page) -> bool:
    try:
        url = page.url.lower()
        if any(word in url for word in ("/login", "/auth", "sign-in", "signin")):
            # ログイン画面でもコード入力中は未ログイン
            text = await page.locator("body").inner_text(timeout=3000)
            if not any(word in text for word in ("ログアウト", "注文履歴", "アカウント情報")):
                return False
        text = await page.locator("body").inner_text(timeout=3000)
        if any(word in text for word in ("ログアウト", "注文履歴", "アカウント情報", "order history", "log out", "sign out")):
            return True
        # メール入力欄が残っていれば未ログイン
        email_fields = page.locator('input[type="email"], input[autocomplete="email"]')
        for index in range(min(await email_fields.count(), 5)):
            if await email_fields.nth(index).is_visible():
                return False
        return "/account" in url
    except Exception:
        return False

async def transfer_auth_cookies(source: BrowserContext, targets: list[BrowserContext]) -> int:
    """認証Cookieだけを他窓へ引き継ぐ。戻り値は引き継いだCookie数（値は出さない）。"""
    cookies = filter_auth_cookies(await source.cookies())
    if not cookies:
        return 0
    for target in targets:
        await target.add_cookies(cookies)
    return len(cookies)


def login_status_from_cookies(seat: SeatConfig, cookies: list[dict[str, Any]]) -> dict[str, Any]:
    """認証Cookieの有無だけでログイン状態の可能性を判定する（画面は開かない）。

    Cookieがある＝ログイン済みとは断定しない。ない席は未ログインの可能性として警告対象。
    """
    auth = filter_auth_cookies(cookies)
    return {
        "label": seat.label,
        "seat_no": seat.seat_no,
        "auth_cookie_count": len(auth),
        "possibly_logged_in": bool(auth),
        "warning": None if auth else f"{seat.label}: 未ログインの可能性（認証Cookieなし）。事前ログインをしてください",
    }

def login_warnings(results: list[dict[str, Any]]) -> list[str]:
    return [r["warning"] for r in results if r.get("warning")]

async def check_login_states(contexts: dict[str, BrowserContext], config: BotConfig, logger: Logger) -> list[dict[str, Any]]:
    """スタンバイ開始時のログイン確認のみ。ログイン画面を開かず、コード送信もしない。"""
    results: list[dict[str, Any]] = []
    for seat in config.seats:
        context = contexts.get(seat.name)
        try:
            cookies = await context.cookies() if context is not None else []
        except Exception:
            cookies = []
        result = login_status_from_cookies(seat, cookies)
        results.append(result)
        if result["warning"]:
            logger.log(seat.label, f"WARNING {result['warning']}")
        else:
            logger.log(seat.label, "ログイン状態: 認証Cookieあり（ログイン済みの可能性、断定しません）")
    warnings = login_warnings(results)
    if warnings:
        logger.log("main", f"WARNING 未ログインの可能性がある席が{len(warnings)}席あります。スタンバイは続行しますが、事前ログインを推奨します")
    else:
        logger.log("main", "ログイン確認: 全席に認証Cookieあり（ログイン済みの可能性）")
    # 管理画面（司令塔）へ警告を反映
    try:
        async with _queue_monitor_lock:
            _queue_monitor_data["login_warnings"] = warnings
            _queue_monitor_data["login_checked_at"] = datetime.now().strftime("%H:%M:%S")
            QUEUE_MONITOR_PATH.parent.mkdir(parents=True, exist_ok=True)
            temp_path = QUEUE_MONITOR_PATH.with_suffix(".tmp")
            temp_path.write_text(json.dumps(_queue_monitor_data, ensure_ascii=False, indent=2), encoding="utf-8")
            temp_path.replace(QUEUE_MONITOR_PATH)
    except Exception:
        pass
    return results

async def pre_login_mode(config: BotConfig) -> None:
    if async_playwright is None:
        raise RuntimeError("Playwright が未導入です。setup.bat を実行してください")
    print("【事前ログイン】スタート前に行う準備です。12席すべてのChromeを開きます。管理画面で保存したメールアドレスを各窓へ自動入力します。")
    print("コード送信はまず各アカウントの1窓目だけ行います（同じメールへ複数コードを送ると前のコードが無効になる可能性があるため）。")
    print("1窓目でコードを入力してログインが完了すると、認証Cookieだけを同じアカウントの他2窓へ引き継ぎます（カートCookieは引き継ぎません）。")
    print("引き継ぎでログイン状態にならない窓は、その窓へコード送信して個別入力に切り替えます。")
    print("パスワードや認証コードはこのツールへ入力しないでください。コードは各Chromeで入力してください。")
    grouped = seats_by_account(config)
    async with async_playwright() as playwright:
        contexts: dict[str, BrowserContext] = {}
        pages: dict[str, Page] = {}
        try:
            profiles_by_name = {profile.name: profile for profile in config.profiles}
            for seat in config.seats:
                profile = profiles_by_name[seat.profile]
                context = await launch_context(playwright, profile, seat)
                contexts[seat.name] = context
                page = context.pages[0] if context.pages else await context.new_page()
                pages[seat.name] = page
                try:
                    await page.goto(
                        "https://www.mellojoyjapan.com/account",
                        wait_until="domcontentloaded",
                        timeout=60_000,
                    )
                    await page.wait_for_timeout(1500)
                except Exception:
                    print(f"[{seat.label}] ログイン画面を開けませんでした（未確認）")
                    continue
                if await is_logged_in(page):
                    print(f"[{seat.label}] ログイン済みの可能性があります")
                    continue
                filled = await fill_login_email(page, profile.email)
                print(f"[{seat.label}] メールアドレス{'自動入力済み' if filled else '未入力（管理画面で保存してください）'}")
            # 各アカウント1窓目だけコード送信
            pending: dict[str, list[SeatConfig]] = {}
            for account, seats in grouped.items():
                first = seats[0]
                if await is_logged_in(pages[first.name]):
                    pending[account] = seats
                    continue
                sent = await submit_login_email(pages[first.name])
                print(f"[{first.label}] コード送信{'しました。届いたコードをこの窓へ入力してください' if sent else 'ボタンを押せませんでした。手動で送信してください'}")
                pending[account] = seats
            # ログイン完了を監視し、完了したアカウントから順にCookie引き継ぎ
            deadline = datetime.now() + timedelta(minutes=15)
            done: set[str] = set()
            while pending and datetime.now() < deadline:
                for account, seats in list(pending.items()):
                    first = seats[0]
                    if not await is_logged_in(pages[first.name]):
                        continue
                    print(f"[{first.label}] ログイン完了を検知しました")
                    siblings = seats[1:]
                    if siblings:
                        try:
                            count = await transfer_auth_cookies(
                                contexts[first.name],
                                [contexts[seat.name] for seat in siblings],
                            )
                        except Exception:
                            count = 0
                        print(f"[{first.label}] 認証Cookie {count}件を他{len(siblings)}窓へ引き継ぎました（カートは引き継いでいません）")
                        for seat in siblings:
                            try:
                                await pages[seat.name].goto(
                                    "https://www.mellojoyjapan.com/account",
                                    wait_until="domcontentloaded",
                                    timeout=60_000,
                                )
                                await pages[seat.name].wait_for_timeout(1500)
                            except Exception:
                                pass
                            if await is_logged_in(pages[seat.name]):
                                print(f"[{seat.label}] 引き継ぎでログイン状態になりました")
                            else:
                                profile = profiles_by_name[seat.profile]
                                await fill_login_email(pages[seat.name], profile.email)
                                sent = await submit_login_email(pages[seat.name])
                                print(f"[{seat.label}] 引き継ぎではログイン状態にならなかったため、個別にコード送信{'しました。この窓へコードを入力してください' if sent else 'できませんでした。手動で送信してください'}")
                    done.add(account)
                    del pending[account]
                if pending:
                    await asyncio.sleep(2)
            if pending:
                print("15分以内にログイン完了を検知できないアカウントがあります。各窓で手動ログインしてください。")
            await asyncio.to_thread(input, "全席のログイン後、Enterを押してください: ")
        finally:
            for context in contexts.values():
                await context.close()


# 旧名互換
login_mode = pre_login_mode

async def run_mode(config: BotConfig, config_path: Path, start_now: bool = False) -> None:
    if async_playwright is None:
        raise RuntimeError("Playwright が未導入です。setup.bat を実行してください")

    release = next_release_datetime(config.release_time)
    logger = Logger()
    offset = estimate_clock_offset_seconds()
    if offset is not None and abs(offset) >= 1:
        logger.log("main", f"WARNING PC clock offset {offset:+.1f}s; schedule adjusted to store time")
        release -= timedelta(seconds=offset)
    elif offset is not None:
        logger.log("main", f"PC clock offset {offset:+.1f}s")
    else:
        logger.log("main", "PC clock offset could not be checked")
    logger.log("main", f"version={VERSION} release={release.isoformat(timespec='seconds')}")
    if start_now and config.seat_end_time:
        now = datetime.now()
        end_clock = datetime.strptime(config.seat_end_time, "%H:%M").replace(year=release.year, month=release.month, day=release.day)
        if end_clock <= now:
            end_clock = now
        adjusted_seats = []
        total = len(config.seats)
        for index, seat in enumerate(config.seats):
            frame_at = now if total == 1 else now + (end_clock - now) * index / (total - 1)
            adjusted_seats.append(replace(seat, frame_minutes_before_release=(release - frame_at).total_seconds() / 60))
        config = replace(config, seats=tuple(adjusted_seats))
        logger.log("main", f"start-now: {now:%H:%M:%S}-{end_clock:%H:%M:%S} evenly")
    if config.seat_start_time:
        logger.log(
            "main",
            f"seat range {config.seat_start_time}-{config.seat_end_time} / tabs per account={config.tabs_per_account} / total seats={len(config.seats)}",
        )
    logger.log("main", f"log={logger.path}")
    config_state = ConfigState(config_path, config, logger)

    async def watch_config() -> None:
        while True:
            await asyncio.sleep(3)
            config_state.refresh()

    watcher = asyncio.create_task(watch_config())
    inventory_watcher = InventoryWatcher(config_state, release, logger)
    inventory_task = asyncio.create_task(inventory_watcher.run())
    eta_task = asyncio.create_task(eta_probe(config, release, logger))

    async with async_playwright() as playwright:
        contexts: dict[str, BrowserContext] = {}
        try:
            profiles_by_name = {profile.name: profile for profile in config.profiles}
            for seat in config.seats:
                contexts[seat.name] = await launch_context(playwright, profiles_by_name[seat.profile], seat)
            inventory_watcher.context = contexts[config.seats[0].name]
            # スタンバイ開始時はログイン処理をしない。確認と警告のみ（ログイン画面・コード送信なし）
            await check_login_states(contexts, config, logger)
            await asyncio.gather(
                *(
                    run_seat(contexts[seat.name], seat, index, config, release, logger, config_state, inventory_watcher)
                    for index, seat in enumerate(config.seats)
                )
            )
            print("\n全席で直リンクを開きました。決済は手動で行ってください。")
            print("決済が終わるまでChromeを閉じないでください。")
            await asyncio.to_thread(input, "終了するときはEnterを押してください: ")
        finally:
            watcher.cancel()
            inventory_task.cancel()
            eta_task.cancel()
            for context in contexts.values():
                await context.close()


async def test_mode(config: BotConfig, config_path: Path) -> None:
    if async_playwright is None:
        raise RuntimeError("Playwright が未導入です。setup.bat を実行してください")
    logger = Logger()
    logger.log("test", f"動作テスト開始 version={VERSION}（注文・決済はしません）")
    offset = estimate_clock_offset_seconds()
    logger.log("test", f"PC時計ずれ: {offset:+.1f}秒" if offset is not None else "PC時計ずれ: 確認できませんでした")
    logger.log("test", f"アカウント={len(config.profiles)} 席={len(config.seats)} キーワード={list(config.keywords)}")
    async with async_playwright() as playwright:
        contexts: dict[str, BrowserContext] = {}
        try:
            profiles_by_name = {profile.name: profile for profile in config.profiles}
            for seat in config.seats:
                profile = profiles_by_name[seat.profile]
                context = await launch_context(playwright, profile, seat)
                contexts[seat.name] = context
                page = context.pages[0] if context.pages else await context.new_page()
                try:
                    await page.goto("https://www.mellojoyjapan.com/account", wait_until="domcontentloaded", timeout=30_000)
                    await page.wait_for_timeout(2000)
                    state = await page_state(page)
                    logged_in = "login" not in page.url.lower() and "sign" not in page.url.lower()
                    logger.log(seat.label, f"ログイン状態={'保存済みの可能性' if logged_in else '要ログイン'} {state}")
                except Exception as exc:
                    logger.log(seat.label, f"ログイン確認失敗: {exc.__class__.__name__}")
                if seat.window_index != 1:
                    continue
                try:
                    ip_page = await context.new_page()
                    await ip_page.goto("https://api.ipify.org?format=json", wait_until="domcontentloaded", timeout=15_000)
                    ip_text = await ip_page.locator("body").inner_text(timeout=5000)
                    ip = json.loads(ip_text).get("ip", "")
                    logger.log(profile.name, f"接続IP={ip or '取得失敗'} proxy={'あり' if profile.proxy_url else 'なし'}")
                    await ip_page.close()
                except Exception as exc:
                    logger.log(profile.name, f"接続IP確認失敗: {exc.__class__.__name__}")
            # Product fetch and cart generation dry run through first profile.
            config_state = ConfigState(config_path, config, logger)
            watcher = InventoryWatcher(config_state, datetime.now(), logger)
            watcher.context = contexts[config.seats[0].name]
            try:
                products = await watcher.fetch_products()
                available = available_variants(products)
                selected = select_products(available, config)
                logger.log("test", f"商品一覧取得OK: {len(products)}件 / 在庫あり {len(available)}種")
                if selected:
                    url = "https://www.mellojoyjapan.com/cart/" + ",".join(
                        f"{item['variant_id']}:{config.quantity_per_product}" for item in selected
                    )
                    logger.log("test", f"カート生成テストOK: {url}")
                else:
                    logger.log("test", "カート生成テスト: 現在キーワードに合う在庫なし（発売前なら正常）")
            except Exception as exc:
                logger.log("test", f"商品一覧取得失敗: {exc.__class__.__name__}: {exc}")
            logger.log("test", "動作テスト完了")
            await asyncio.to_thread(input, "確認したらEnterを押してください: ")
        finally:
            for context in contexts.values():
                await context.close()


def print_schedule(config: BotConfig) -> None:
    release = next_release_datetime(config.release_time)
    print(f"release: {release:%Y-%m-%d %H:%M:%S}")
    for seat in config.seats:
        frame_at = frame_datetime(release, seat.frame_minutes_before_release)
        print(f"{seat.label} (account={seat.profile} profile_dir=profiles/{seat.profile_dir_name}): frame {frame_at:%H:%M:%S}")
    cart_at = release + timedelta(seconds=config.cart_open_delay_seconds)
    print(f"cart: {cart_at:%H:%M:%S}")


def main() -> int:
    parser = argparse.ArgumentParser(description="Mellojoy launch assistant prototype")
    parser.add_argument("--config", default="config.json", help="設定JSON")
    parser.add_argument("--login", "--pre-login", dest="login", action="store_true", help="事前ログイン（スタート前に行う準備。12窓・メール自動入力・コード手動・認証Cookie引き継ぎ）")
    parser.add_argument("--schedule", action="store_true", help="予定時刻だけ表示")
    parser.add_argument("--test", action="store_true", help="注文しない動作テスト")
    parser.add_argument("--start-now", action="store_true", help="最初の設定時刻を無視して今すぐ開始")
    args = parser.parse_args()

    config_path = Path(args.config)
    if not config_path.is_absolute():
        config_path = BASE_DIR / config_path
    if not config_path.exists():
        print(f"設定ファイルがありません: {config_path}", file=sys.stderr)
        print("config.example.json を config.json にコピーして編集してください。", file=sys.stderr)
        return 2

    config = load_config(config_path)
    if args.schedule:
        print_schedule(config)
        return 0
    if args.test:
        asyncio.run(test_mode(config, config_path))
    elif args.login:
        asyncio.run(pre_login_mode(config))
    else:
        asyncio.run(run_mode(config, config_path, start_now=args.start_now))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
