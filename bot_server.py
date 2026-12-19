import json
import math
import os
import re
from datetime import date, datetime, timedelta, timezone
from urllib.parse import quote
from urllib.request import Request as UrlRequest, urlopen

from dotenv import load_dotenv
from fastapi import FastAPI, Header, HTTPException, Query, Request
from linebot.v3 import WebhookHandler
from linebot.v3.exceptions import InvalidSignatureError
from linebot.v3.messaging import (
    ApiClient,
    Configuration,
    FlexContainer,
    FlexMessage,
    LocationAction,
    MessageAction,
    MessagingApi,
    MessagingApiBlob,
    PushMessageRequest,
    QuickReply,
    QuickReplyItem,
    ReplyMessageRequest,
    ShowLoadingAnimationRequest,
    TextMessage,
)
from linebot.v3.webhooks import (
    FollowEvent,
    ImageMessageContent,
    LocationMessageContent,
    MessageEvent,
    TextMessageContent,
)
from core_ai import check_red_flags, handle_image_message, handle_owner_message, supabase

load_dotenv()

app = FastAPI(title="RenalCare AI LINE Bot")

LINE_CHANNEL_SECRET = os.getenv("LINE_CHANNEL_SECRET", "").strip()
LINE_CHANNEL_ACCESS_TOKEN = os.getenv("LINE_CHANNEL_ACCESS_TOKEN", "").strip()
DASHBOARD_URL = os.getenv("DASHBOARD_URL", "").strip()
CRON_SECRET = os.getenv("CRON_SECRET", "").strip()

handler = WebhookHandler(LINE_CHANNEL_SECRET)
configuration = Configuration(access_token=LINE_CHANNEL_ACCESS_TOKEN)

TW_TZ = timezone(timedelta(hours=8))


# === 共用工具：電話清洗、URL、Google 行事曆、距離計算 ===
def sanitize_tel_uri(phone: str | None) -> str:
    """將電話號碼清洗成 LINE Flex Message 合法的 tel: URI"""
    if not phone:
        return ""
    cleaned = re.sub(r"[^0-9+]", "", str(phone))
    return f"tel:{cleaned}" if len(cleaned) >= 7 else ""


def parse_iso_date(val) -> date | None:
    if not val:
        return None
    try:
        return date.fromisoformat(str(val)[:10])
    except Exception:
        return None


def get_cat_dashboard_url(cat_id: int, role: str | None = None) -> str:
    if not DASHBOARD_URL.startswith("https://"):
        return ""
    sep = "&" if "?" in DASHBOARD_URL else "?"
    url = f"{DASHBOARD_URL}{sep}cat_id={cat_id}"
    if role in ("owner", "vet", "sitter"):
        url += f"&role={role}"
    return url


def build_google_calendar_url(cat: dict) -> str:
    """免登入 Google 行事曆一鍵新增連結（自動帶入回診日、醫院地點與 SOAP 連結）"""
    f_date = parse_iso_date(cat.get("next_followup_date"))
    if not f_date:
        return ""
    ymd = f_date.strftime("%Y%m%d")
    cat_name = cat.get("name") or "毛孩"
    title = f"🐾 {cat_name} 腎臟回診追蹤（RenalCare AI）"
    vet_name = (cat.get("vet_name") or "").strip()
    vet_addr = (cat.get("vet_address") or "").strip()
    vet_phone = (cat.get("vet_phone") or "").strip()
    location = " ".join(x for x in (vet_name, vet_addr) if x)
    vet_url = get_cat_dashboard_url(cat["id"], "vet")

    details_lines = [
        f"毛孩：{cat_name}（{cat.get('ckd_stage') or 'CKD'}）",
        f"主治醫院：{vet_name or '未指定'} {('(' + vet_phone + ')') if vet_phone else ''}".strip(),
        f"診後醫囑：\n{(cat.get('vet_care_plan') or '定期追蹤腎臟與共病指標').strip()}",
    ]
    if vet_url:
        details_lines.append(f"\n醫院端 30 秒 SOAP 報告：{vet_url}")

    return (
        "https://calendar.google.com/calendar/render?action=TEMPLATE"
        f"&text={quote(title)}"
        f"&dates={ymd}T100000/{ymd}T110000"
        "&ctz=Asia/Taipei"
        f"&details={quote(chr(10).join(details_lines))}"
        f"&location={quote(location)}"
    )


def haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    r = 6371.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.atan2(math.sqrt(a), math.sqrt(1 - a))


def search_nearby_vets_free(lat: float, lon: float, radius_m: int = 5000, limit: int = 4) -> list[dict]:
    """透過 OpenStreetMap Overpass API（100% 免費免 Key）搜尋附近真實動物醫院"""
    overpass_query = (
        f"[out:json][timeout:6];"
        f"("
        f'node["amenity"="veterinary"](around:{radius_m},{lat},{lon});'
        f'way["amenity"="veterinary"](around:{radius_m},{lat},{lon});'
        f");"
        f"out center 15;"
    )
    req = UrlRequest(
        "https://overpass-api.de/api/interpreter",
        data=f"data={quote(overpass_query)}".encode("utf-8"),
        headers={"User-Agent": "RenalCareAI-Demo/1.0"},
        method="POST",
    )
    try:
        with urlopen(req, timeout=6) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
    except Exception as e:
        print(f"[Overpass API Warning] {e}")
        return []

    clinics = []
    seen_names = set()
    for el in payload.get("elements", []):
        tags = el.get("tags") or {}
        name = (tags.get("name:zh") or tags.get("name") or "").strip()
        if not name or name in seen_names:
            continue
        c_lat = el.get("lat") or (el.get("center") or {}).get("lat")
        c_lon = el.get("lon") or (el.get("center") or {}).get("lon")
        if c_lat is None or c_lon is None:
            continue

        seen_names.add(name)
        phone = (tags.get("phone") or tags.get("contact:phone") or "").strip()
        addr = (
            tags.get("addr:full")
            or "".join(
                tags.get(k, "")
                for k in ("addr:city", "addr:district", "addr:street", "addr:housenumber")
            )
            or "請點擊下方地圖導航查看詳細地址"
        )
        opening = (tags.get("opening_hours") or "").strip()
        dist = haversine_km(lat, lon, float(c_lat), float(c_lon))

        clinics.append({
            "name": name,
            "phone": phone,
            "address": addr,
            "opening_hours": opening,
            "lat": float(c_lat),
            "lon": float(c_lon),
            "distance_km": round(dist, 2),
        })

    clinics.sort(key=lambda x: x["distance_km"])
    return clinics[:limit]


# === Quick Reply 元件 ===
def build_default_quick_reply() -> QuickReply:
    """底部常駐快速氣泡（含 LINE 原生分享定位找附近醫院）"""
    return QuickReply(
        items=[
            QuickReplyItem(action=LocationAction(label="📍 找附近醫院")),
            QuickReplyItem(action=MessageAction(label="📋 醫囑與回診", text="查看醫囑")),
            QuickReplyItem(action=MessageAction(label="🏥 三視角儀表板", text="儀表板")),
            QuickReplyItem(action=MessageAction(label="🐾 毛孩列表", text="毛孩列表")),
            QuickReplyItem(action=MessageAction(label="📷 拍照指南", text="拍照指南")),
        ]
    )


def build_cat_switch_quick_reply(cats: list[dict]) -> QuickReply:
    items = [
        QuickReplyItem(action=MessageAction(label=f"切換 {c['name']}"[:20], text=f"切換 {c['name']}"))
        for c in cats[:10]
    ]
    items.append(QuickReplyItem(action=LocationAction(label="📍 找附近醫院")))
    items.append(QuickReplyItem(action=MessageAction(label="🏥 三視角儀表板", text="儀表板")))
    return QuickReply(items=items[:13])


# === Flex Message 卡片建構區 ===
def build_action_footer_card(cat: dict, is_urgent: bool = False) -> FlexMessage | None:
    """日常回覆下方按鈕卡片；若觸發紅旗／異常則自動置頂「一鍵撥打主治醫院」"""
    cat_id = cat["id"]
    cat_name = cat.get("name") or "毛孩"
    owner_url = get_cat_dashboard_url(cat_id, "owner")
    tel_uri = sanitize_tel_uri(cat.get("vet_phone"))
    vet_name = (cat.get("vet_name") or "主治醫院").strip()

    buttons = []
    if is_urgent and tel_uri:
        buttons.append({
            "type": "button",
            "style": "primary",
            "color": "#C62828",
            "height": "sm",
            "action": {
                "type": "uri",
                "label": f"📞 立即致電 {vet_name}"[:40],
                "uri": tel_uri,
            },
        })
    if owner_url:
        buttons.append({
            "type": "button",
            "style": "primary",
            "color": "#2E7D32",
            "height": "sm",
            "action": {
                "type": "uri",
                "label": f"📊 開啟「{cat_name}」儀表板"[:40],
                "uri": owner_url,
            },
        })
    if not buttons:
        return None

    bubble = {
        "type": "bubble",
        "size": "kilo",
        "body": {
            "type": "box",
            "layout": "vertical",
            "spacing": "sm",
            "paddingAll": "10px",
            "contents": buttons,
        },
    }
    return FlexMessage(
        alt_text=f"開啟 {cat_name} 照護功能",
        contents=FlexContainer.from_dict(bubble),
    )


def build_three_role_dashboard_card(cat: dict) -> FlexMessage | TextMessage:
    cat_id = cat["id"]
    cat_name = cat.get("name") or "毛孩"
    stage = cat.get("ckd_stage") or "CKD 追蹤中"
    owner_url = get_cat_dashboard_url(cat_id, "owner")
    vet_url = get_cat_dashboard_url(cat_id, "vet")
    sitter_url = get_cat_dashboard_url(cat_id, "sitter")

    if not owner_url:
        return TextMessage(text="⚠️ 尚未於伺服器設定公開儀表板網址（DASHBOARD_URL）。")

    bubble = {
        "type": "bubble",
        "header": {
            "type": "box",
            "layout": "vertical",
            "backgroundColor": "#1B5E20",
            "paddingAll": "14px",
            "contents": [
                {"type": "text", "text": "RenalCare AI 跨系統儀表板", "color": "#C8E6C9", "size": "xs", "weight": "bold"},
                {"type": "text", "text": f"🐾 {cat_name}｜{stage}", "color": "#FFFFFF", "size": "lg", "weight": "bold", "margin": "xs", "wrap": True},
            ],
        },
        "body": {
            "type": "box",
            "layout": "vertical",
            "spacing": "sm",
            "paddingAll": "14px",
            "contents": [
                {"type": "text", "text": "請選擇要開啟的協同角色視角：", "size": "sm", "color": "#555555", "wrap": True},
                {"type": "button", "style": "primary", "color": "#2E7D32", "height": "sm", "margin": "md", "action": {"type": "uri", "label": "👤 飼主端｜趨勢與乾濕混餵", "uri": owner_url}},
                {"type": "button", "style": "primary", "color": "#1565C0", "height": "sm", "action": {"type": "uri", "label": "🏥 醫院端｜30秒 SOAP 與醫囑", "uri": vet_url}},
                {"type": "button", "style": "primary", "color": "#EF6C00", "height": "sm", "action": {"type": "uri", "label": "🤝 保母端｜低壓力代顧 SOP", "uri": sitter_url}},
            ],
        },
    }
    return FlexMessage(
        alt_text=f"開啟 {cat_name} 三視角協同儀表板",
        contents=FlexContainer.from_dict(bubble),
    )


def build_care_plan_card(cat: dict) -> FlexMessage:
    """整合最新獸醫醫囑、下次建議回診日、一鍵加入行事曆與一鍵撥打醫院電話"""
    cat_id = cat["id"]
    cat_name = cat.get("name") or "毛孩"
    stage = cat.get("ckd_stage") or "CKD"
    target_food = cat.get("target_food_g") or "-"
    target_water = cat.get("target_water_ml") or "-"
    base_w = cat.get("baseline_weight_kg") or "-"
    vet_name = (cat.get("vet_name") or "").strip() or "尚未設定主治醫院"
    vet_phone = (cat.get("vet_phone") or "").strip()
    tel_uri = sanitize_tel_uri(vet_phone)
    f_date = parse_iso_date(cat.get("next_followup_date"))
    gcal_url = build_google_calendar_url(cat)

    followup_line = "📅 下次回診：尚未排定"
    if f_date:
        days_left = (f_date - datetime.now(TW_TZ).date()).days
        if days_left > 0:
            followup_line = f"📅 下次回診：{f_date.isoformat()}（倒數 {days_left} 天）"
        elif days_left == 0:
            followup_line = f"📅 下次回診：{f_date.isoformat()}（就是今天！）"
        else:
            followup_line = f"📅 下次回診：{f_date.isoformat()}（已逾期 {abs(days_left)} 天）"

    vet_plan = (cat.get("vet_care_plan") or "").strip() or (
        "目前尚未建立專屬診後醫囑。\n"
        "可開啟「合作醫院端」更新營養策略、醫院電話與回診日期，儲存後將即時同步至此。"
    )

    body_contents = [
        {
            "type": "box",
            "layout": "vertical",
            "backgroundColor": "#F1F8E9",
            "cornerRadius": "8px",
            "paddingAll": "10px",
            "contents": [
                {"type": "text", "text": f"🎯 每日目標：食量 {target_food}g ｜ 飲水 {target_water}ml", "size": "sm", "weight": "bold", "color": "#1B5E20", "wrap": True},
                {"type": "text", "text": f"🏥 主治醫院：{vet_name}" + (f"（{vet_phone}）" if vet_phone else ""), "size": "xs", "color": "#4E6E58", "margin": "xs", "wrap": True},
                {"type": "text", "text": followup_line, "size": "xs", "weight": "bold", "color": "#1565C0", "margin": "xs", "wrap": True},
                {"type": "text", "text": f"⚖️ 基準體重：{base_w} kg", "size": "xs", "color": "#666666", "margin": "xs"},
            ],
        },
        {"type": "text", "text": "🏥 獸醫診後醫囑與營養計畫", "size": "sm", "weight": "bold", "color": "#1565C0", "margin": "md"},
        {"type": "text", "text": vet_plan, "size": "sm", "color": "#333333", "margin": "xs", "wrap": True},
    ]

    footer_buttons = []
    if gcal_url:
        footer_buttons.append({
            "type": "button",
            "style": "primary",
            "color": "#0277BD",
            "height": "sm",
            "action": {"type": "uri", "label": "📅 加入 Google 行事曆提醒", "uri": gcal_url},
        })
    if tel_uri:
        footer_buttons.append({
            "type": "button",
            "style": "primary",
            "color": "#C62828",
            "height": "sm",
            "action": {"type": "uri", "label": f"📞 撥打 {vet_name}"[:40], "uri": tel_uri},
        })
    owner_url = get_cat_dashboard_url(cat_id, "owner")
    if owner_url:
        footer_buttons.append({
            "type": "button",
            "style": "secondary",
            "height": "sm",
            "action": {"type": "uri", "label": "📊 開啟儀表板與乾濕混餵", "uri": owner_url},
        })

    bubble = {
        "type": "bubble",
        "header": {
            "type": "box",
            "layout": "vertical",
            "backgroundColor": "#1565C0",
            "paddingAll": "14px",
            "contents": [
                {"type": "text", "text": "Vet-to-Home 醫囑與回診同步", "color": "#BBDEFB", "size": "xs", "weight": "bold"},
                {"type": "text", "text": f"📋 {cat_name}（{stage}）", "color": "#FFFFFF", "size": "lg", "weight": "bold", "margin": "xs", "wrap": True},
            ],
        },
        "body": {"type": "box", "layout": "vertical", "paddingAll": "14px", "contents": body_contents},
    }
    if footer_buttons:
        bubble["footer"] = {
            "type": "box",
            "layout": "vertical",
            "spacing": "sm",
            "paddingAll": "12px",
            "contents": footer_buttons,
        }

    return FlexMessage(alt_text=f"{cat_name} 最新醫囑與回診排程", contents=FlexContainer.from_dict(bubble))


def build_followup_reminder_card(cat: dict, days_left: int) -> FlexMessage:
    """回診前自動推播卡片（附 SOAP 連結、一鍵致電醫院與行事曆按鈕）"""
    cat_name = cat.get("name") or "毛孩"
    f_date_str = str(cat.get("next_followup_date") or "未設定")[:10]
    vet_name = (cat.get("vet_name") or "").strip() or "合作動物醫院"
    vet_phone = (cat.get("vet_phone") or "").strip()
    tel_uri = sanitize_tel_uri(vet_phone)
    vet_url = get_cat_dashboard_url(cat["id"], "vet")
    gcal_url = build_google_calendar_url(cat)

    if days_left <= 0:
        badge = "今天就是回診日！"
        header_color = "#D84315"
    else:
        badge = f"距離建議回診還有 {days_left} 天"
        header_color = "#1565C0"

    plan_preview = (cat.get("vet_care_plan") or "請攜帶居家飲食與血檢趨勢摘要與醫師確認").strip()[:160]

    footer_buttons = []
    if vet_url:
        footer_buttons.append({
            "type": "button",
            "style": "primary",
            "color": "#2E7D32",
            "height": "sm",
            "action": {"type": "uri", "label": "🏥 開啟 30 秒 SOAP（給醫師看）", "uri": vet_url},
        })
    if tel_uri:
        footer_buttons.append({
            "type": "button",
            "style": "primary",
            "color": "#C62828",
            "height": "sm",
            "action": {"type": "uri", "label": f"📞 致電 {vet_name} 確認預約"[:40], "uri": tel_uri},
        })
    if gcal_url:
        footer_buttons.append({
            "type": "button",
            "style": "secondary",
            "height": "sm",
            "action": {"type": "uri", "label": "📅 加入 Google 行事曆", "uri": gcal_url},
        })

    bubble = {
        "type": "bubble",
        "header": {
            "type": "box",
            "layout": "vertical",
            "backgroundColor": header_color,
            "paddingAll": "14px",
            "contents": [
                {"type": "text", "text": "🔔 RenalCare 定時回診提醒", "color": "#FFE0B2", "size": "xs", "weight": "bold"},
                {"type": "text", "text": f"🐾 {cat_name}｜{badge}", "color": "#FFFFFF", "size": "md", "weight": "bold", "margin": "xs", "wrap": True},
            ],
        },
        "body": {
            "type": "box",
            "layout": "vertical",
            "spacing": "sm",
            "paddingAll": "14px",
            "contents": [
                {"type": "text", "text": f"📅 預定日期：{f_date_str}", "size": "sm", "weight": "bold", "color": "#333333"},
                {"type": "text", "text": f"🏥 動物醫院：{vet_name}" + (f"（{vet_phone}）" if vet_phone else ""), "size": "sm", "color": "#444444", "wrap": True},
                {"type": "text", "text": f"📋 醫囑備忘：{plan_preview}", "size": "xs", "color": "#666666", "wrap": True},
                {"type": "text", "text": "💡 低壓力小提醒：若只需討論數值或領取處方糧，可先致電詢問能否由飼主單獨帶 SOAP 報告回診，減少毛孩外出緊迫。", "size": "xs", "color": "#2E7D32", "wrap": True},
            ],
        },
    }
    if footer_buttons:
        bubble["footer"] = {
            "type": "box",
            "layout": "vertical",
            "spacing": "sm",
            "paddingAll": "12px",
            "contents": footer_buttons,
        }

    return FlexMessage(alt_text=f"🔔 {cat_name} 回診提醒：{badge}", contents=FlexContainer.from_dict(bubble))


def build_nearby_vets_carousel(lat: float, lon: float, clinics: list[dict], cat: dict) -> FlexMessage:
    """建立附近動物醫院橫向滑動卡片（含真實距離、一鍵撥號與 Google 地圖導航）"""
    bubbles = []

    # 1. 若毛孩已有設定主治醫院，排在最前面方便緊急直撥
    p_name = (cat.get("vet_name") or "").strip()
    p_tel = sanitize_tel_uri(cat.get("vet_phone"))
    p_addr = (cat.get("vet_address") or "").strip()
    if p_name and p_tel:
        p_nav_url = f"https://www.google.com/maps/search/?api=1&query={quote(p_name + ' ' + p_addr)}"
        bubbles.append({
            "type": "bubble",
            "size": "kilo",
            "header": {
                "type": "box",
                "layout": "vertical",
                "backgroundColor": "#C62828",
                "paddingAll": "12px",
                "contents": [
                    {"type": "text", "text": "⭐ 已綁定主治醫院（優先建議）", "color": "#FFCDD2", "size": "xs", "weight": "bold"},
                    {"type": "text", "text": p_name, "color": "#FFFFFF", "size": "md", "weight": "bold", "margin": "xs", "wrap": True},
                ],
            },
            "body": {
                "type": "box",
                "layout": "vertical",
                "spacing": "xs",
                "paddingAll": "12px",
                "contents": [
                    {"type": "text", "text": f"📞 {cat.get('vet_phone')}", "size": "sm", "weight": "bold", "color": "#333333"},
                    {"type": "text", "text": f"📍 {p_addr or '點擊下方開啟 Google 地圖導航'}", "size": "xs", "color": "#666666", "wrap": True},
                ],
            },
            "footer": {
                "type": "box",
                "layout": "vertical",
                "spacing": "sm",
                "paddingAll": "10px",
                "contents": [
                    {"type": "button", "style": "primary", "color": "#C62828", "height": "sm", "action": {"type": "uri", "label": "📞 一鍵撥打主治醫院", "uri": p_tel}},
                    {"type": "button", "style": "secondary", "height": "sm", "action": {"type": "uri", "label": "🗺️ Google 地圖導航", "uri": p_nav_url}},
                ],
            },
        })

    # 2. 加入 OpenStreetMap 即時查到的附近真實動物醫院
    for c in clinics:
        c_tel = sanitize_tel_uri(c.get("phone"))
        nav_url = f"https://www.google.com/maps/search/?api=1&query={quote(c['name'])}&center={c['lat']},{c['lon']}"
        direct_nav = f"https://www.google.com/maps/dir/?api=1&destination={c['lat']},{c['lon']}"

        footer_btns = []
        if c_tel:
            footer_btns.append({
                "type": "button",
                "style": "primary",
                "color": "#2E7D32",
                "height": "sm",
                "action": {"type": "uri", "label": f"📞 撥打 {c['phone']}"[:40], "uri": c_tel},
            })
        else:
            footer_btns.append({
                "type": "button",
                "style": "primary",
                "color": "#1565C0",
                "height": "sm",
                "action": {"type": "uri", "label": "📞 查電話與營業狀態", "uri": nav_url},
            })
        footer_btns.append({
            "type": "button",
            "style": "secondary",
            "height": "sm",
            "action": {"type": "uri", "label": "🗺️ 立即導航前往", "uri": direct_nav},
        })

        body_items = [
            {"type": "text", "text": f"📏 距離約 {c['distance_km']} 公里", "size": "sm", "weight": "bold", "color": "#2E7D32"},
            {"type": "text", "text": f"📍 {c['address']}", "size": "xs", "color": "#555555", "wrap": True},
        ]
        if c.get("opening_hours"):
            body_items.append({"type": "text", "text": f"🕒 {c['opening_hours']}", "size": "xs", "color": "#777777", "wrap": True})

        bubbles.append({
            "type": "bubble",
            "size": "kilo",
            "header": {
                "type": "box",
                "layout": "vertical",
                "backgroundColor": "#1B5E20",
                "paddingAll": "12px",
                "contents": [
                    {"type": "text", "text": "🏥 附近動物醫院（OSM 即時定位）", "color": "#C8E6C9", "size": "xs", "weight": "bold"},
                    {"type": "text", "text": c["name"], "color": "#FFFFFF", "size": "md", "weight": "bold", "margin": "xs", "wrap": True},
                ],
            },
            "body": {"type": "box", "layout": "vertical", "spacing": "xs", "paddingAll": "12px", "contents": body_items},
            "footer": {"type": "box", "layout": "vertical", "spacing": "sm", "paddingAll": "10px", "contents": footer_btns},
        })

    # 3. 最後一張固定附 Google Maps 即時營業／24H 急診搜尋卡片（100% 免費且永不漏網）
    gmaps_nearby = f"https://www.google.com/maps/search/{quote('動物醫院')}/@{lat},{lon},15z"
    gmaps_24h = f"https://www.google.com/maps/search/{quote('24小時動物醫院 急診')}/@{lat},{lon},14z"
    bubbles.append({
        "type": "bubble",
        "size": "kilo",
        "header": {
            "type": "box",
            "layout": "vertical",
            "backgroundColor": "#37474F",
            "paddingAll": "12px",
            "contents": [
                {"type": "text", "text": "🚑 即時營業與夜間急診搜尋", "color": "#CFD8DC", "size": "xs", "weight": "bold"},
                {"type": "text", "text": "Google 地圖完整清單", "color": "#FFFFFF", "size": "md", "weight": "bold", "margin": "xs"},
            ],
        },
        "body": {
            "type": "box",
            "layout": "vertical",
            "paddingAll": "12px",
            "contents": [
                {
                    "type": "text",
                    "text": "若為夜間急診或想確認目前即時營業狀態與評價，請點擊下方按鈕開啟 Google 地圖直接查詢與撥號。",
                    "size": "xs",
                    "color": "#555555",
                    "wrap": True,
                }
            ],
        },
        "footer": {
            "type": "box",
            "layout": "vertical",
            "spacing": "sm",
            "paddingAll": "10px",
            "contents": [
                {"type": "button", "style": "primary", "color": "#D84315", "height": "sm", "action": {"type": "uri", "label": "🚑 搜尋附近 24H 急診醫院", "uri": gmaps_24h}},
                {"type": "button", "style": "primary", "color": "#1565C0", "height": "sm", "action": {"type": "uri", "label": "🗺️ 查看全部附近動物醫院", "uri": gmaps_nearby}},
            ],
        },
    })

    return FlexMessage(
        alt_text="🏥 已為您找到附近動物醫院與緊急聯絡方式",
        contents=FlexContainer.from_dict({"type": "carousel", "contents": bubbles[:10]}),
    )


def build_welcome_card(cat: dict) -> FlexMessage:
    cat_name = cat.get("name") or "毛孩"
    owner_url = get_cat_dashboard_url(cat["id"], "owner")

    footer_buttons = [
        {"type": "button", "style": "secondary", "height": "sm", "action": {"type": "message", "label": "📷 查看拍照辨識指南", "text": "拍照指南"}}
    ]
    if owner_url:
        footer_buttons.insert(
            0,
            {"type": "button", "style": "primary", "color": "#2E7D32", "height": "sm", "action": {"type": "uri", "label": "📊 開啟照護趨勢儀表板", "uri": owner_url}},
        )

    bubble = {
        "type": "bubble",
        "header": {
            "type": "box",
            "layout": "vertical",
            "backgroundColor": "#2E7D32",
            "paddingAll": "16px",
            "contents": [
                {"type": "text", "text": "🐾 RenalCare AI", "color": "#FFFFFF", "size": "xl", "weight": "bold"},
                {"type": "text", "text": "高齡腎貓低壓力・跨系統協同照護助理", "color": "#C8E6C9", "size": "xs", "margin": "xs", "wrap": True},
            ],
        },
        "body": {
            "type": "box",
            "layout": "vertical",
            "spacing": "sm",
            "paddingAll": "14px",
            "contents": [
                {"type": "text", "text": f"歡迎使用！目前預設照護對象為「{cat_name}」。您可以直接操作：", "size": "sm", "color": "#333333", "wrap": True},
                {"type": "text", "text": "💬 直接打字：紀錄食量、飲水、體重或自由詢問照護疑問", "size": "xs", "color": "#555555", "wrap": True},
                {"type": "text", "text": "📷 直接傳照片：自動辨識【全套血檢】【罐頭低磷】【牙齦】【BCS 體態】", "size": "xs", "color": "#555555", "wrap": True},
                {"type": "text", "text": "📍 分享定位：一鍵尋找附近動物醫院並直接撥打電話", "size": "xs", "color": "#555555", "wrap": True},
                {"type": "text", "text": "📅 醫囑與回診：同步獸醫醫囑至行事曆，並於回診前自動推播提醒", "size": "xs", "color": "#555555", "wrap": True},
            ],
        },
        "footer": {"type": "box", "layout": "vertical", "spacing": "sm", "paddingAll": "12px", "contents": footer_buttons},
    }
    return FlexMessage(alt_text="歡迎使用 RenalCare AI 高齡腎貓協同照護助理", contents=FlexContainer.from_dict(bubble))


def build_photo_guide_text() -> str:
    return (
        "📷 【RenalCare AI 零指令拍照辨識指南】\n"
        "直接拍下照片傳送，系統將自動分流判讀：\n\n"
        "1️⃣ 全套血檢／尿檢報告\n"
        "• 支援腎臟（BUN/CREA/SDMA/血磷）、貧血（HCT/HGB）、發炎（WBC/fSAA）與血鉀，自動 OCR 建檔並對比歷史趨勢。\n\n"
        "2️⃣ 貓罐頭／飼料營養標示\n"
        "• 拍清楚背面的「水分、磷含量、熱量」表格，自動換算乾物磷比與 mg/100kcal 並給出紅黃綠燈建議。\n\n"
        "3️⃣ 牙齦健康觀察（貧血／口炎輔助）\n"
        "• 請在【自然白光】下輕翻上唇對焦牙齦拍攝，避免室內黃光造成色偏。\n\n"
        "4️⃣ 體態 BCS 評估\n"
        "• 建議拍攝貓咪站立時的「正上方俯視」或「側面全身」照，長毛貓建議同步輕觸肋骨與脊椎輔助確認。\n\n"
        "⚠️ 本功能僅供居家照護輔助追蹤，不取代獸醫師專業診斷。"
    )


# === 資料庫與角色共用函式 ===
def build_health_status_card(cat: dict) -> FlexMessage:
    """🩺 確認貓咪現在身體狀況：即時彙整體重、飲食、血檢共病與安全護欄狀態"""
    cat_id = cat["id"]
    cat_name = cat.get("name") or "毛孩"
    stage = cat.get("ckd_stage") or "CKD"
    base_w = cat.get("baseline_weight_kg")

    logs = (
        supabase.table("daily_logs")
        .select("timestamp, food_g, water_ml, weight_kg")
        .eq("cat_id", cat_id)
        .order("timestamp", desc=True)
        .limit(10)
        .execute()
        .data
        or []
    )
    labs = (
        supabase.table("medical_records")
        .select("test_date, bun, crea, sdma, phosphorus, extra_metrics")
        .eq("cat_id", cat_id)
        .order("test_date", desc=True)
        .limit(1)
        .execute()
        .data
        or []
    )
    guardrail = check_red_flags(cat_id, cat_data=cat, recent_logs_data=logs)

    latest_w = next((r["weight_kg"] for r in logs if r.get("weight_kg") is not None), None)
    if latest_w is not None and base_w:
        diff_pct = (latest_w - base_w) / base_w * 100
        w_text = f"{latest_w:.2f} kg（較基準 {diff_pct:+.1f}%）"
    elif latest_w is not None:
        w_text = f"{latest_w:.2f} kg"
    else:
        w_text = f"尚無新紀錄（基準 {base_w or '-'} kg）"

    foods = [r["food_g"] for r in logs if r.get("food_g") is not None][:7]
    waters = [r["water_ml"] for r in logs if r.get("water_ml") is not None][:7]
    avg_food = f"{sum(foods) / len(foods):.0f} g" if foods else "尚無紀錄"
    avg_water = f"{sum(waters) / len(waters):.0f} ml" if waters else "尚無紀錄"

    if labs:
        lb = labs[0]
        raw_extra = lb.get("extra_metrics")
        if isinstance(raw_extra, str):
            try:
                extra = json.loads(raw_extra)
            except Exception:
                extra = {}
        elif isinstance(raw_extra, dict):
            extra = raw_extra
        else:
            extra = {}

        parts = []
        if lb.get("crea") is not None:
            parts.append(f"CREA {lb['crea']}")
        if lb.get("phosphorus") is not None:
            parts.append(f"血磷 {lb['phosphorus']}")
        if extra.get("hct_pct") is not None:
            parts.append(f"HCT {extra['hct_pct']}%")
        if extra.get("wbc_k_ul") is not None:
            parts.append(f"WBC {extra['wbc_k_ul']}")
        if extra.get("potassium_meq_l") is not None:
            parts.append(f"血鉀 {extra['potassium_meq_l']}")
        lab_text = f"{lb.get('test_date', '')}｜" + (" / ".join(parts) if parts else "已建檔")
    else:
        lab_text = "尚無血檢紀錄（可直接拍血檢單上傳）"

    is_red = guardrail["is_red_flag"]
    header_color = "#C62828" if is_red else "#2E7D32"
    status_badge = "⚠️ 觸發安全護欄警示" if is_red else "✅ 目前狀態穩定（未觸發紅旗）"
    status_detail = "；".join(guardrail["reasons"]) if is_red else "體重與近期攝食量皆維持在安全區間內。"

    footer_btns = []
    tel_uri = sanitize_tel_uri(cat.get("vet_phone"))
    vet_name = (cat.get("vet_name") or "主治醫院").strip()
    if is_red and tel_uri:
        footer_btns.append({
            "type": "button",
            "style": "primary",
            "color": "#C62828",
            "height": "sm",
            "action": {"type": "uri", "label": f"📞 立即致電 {vet_name}"[:40], "uri": tel_uri},
        })
    owner_url = get_cat_dashboard_url(cat_id, "owner")
    if owner_url:
        footer_btns.append({
            "type": "button",
            "style": "primary",
            "color": "#2E7D32",
            "height": "sm",
            "action": {"type": "uri", "label": "📊 查看完整趨勢與共病圖表", "uri": owner_url},
        })

    bubble = {
        "type": "bubble",
        "header": {
            "type": "box",
            "layout": "vertical",
            "backgroundColor": header_color,
            "paddingAll": "14px",
            "contents": [
                {"type": "text", "text": "🩺 即時健康狀況快報", "color": "#FFFFFF", "size": "xs", "weight": "bold"},
                {"type": "text", "text": f"🐾 {cat_name}（{stage}）", "color": "#FFFFFF", "size": "lg", "weight": "bold", "margin": "xs", "wrap": True},
            ],
        },
        "body": {
            "type": "box",
            "layout": "vertical",
            "spacing": "sm",
            "paddingAll": "14px",
            "contents": [
                {"type": "text", "text": status_badge, "size": "sm", "weight": "bold", "color": header_color, "wrap": True},
                {"type": "text", "text": status_detail, "size": "xs", "color": "#555555", "wrap": True},
                {"type": "separator", "margin": "sm"},
                {"type": "text", "text": f"⚖️ 最新體重：{w_text}", "size": "sm", "color": "#333333", "wrap": True},
                {"type": "text", "text": f"🥣 近 7 筆均值：食量 {avg_food} ｜ 飲水 {avg_water}", "size": "sm", "color": "#333333", "wrap": True},
                {"type": "text", "text": f"🎯 每日目標：食量 {cat.get('target_food_g') or '-'}g ｜ 飲水 {cat.get('target_water_ml') or '-'}ml", "size": "xs", "color": "#666666", "wrap": True},
                {"type": "text", "text": f"🩸 最新血檢：{lab_text}", "size": "xs", "color": "#1565C0", "margin": "xs", "wrap": True},
            ],
        },
    }
    if footer_btns:
        bubble["footer"] = {
            "type": "box",
            "layout": "vertical",
            "spacing": "sm",
            "paddingAll": "12px",
            "contents": footer_btns,
        }

    return FlexMessage(alt_text=f"🩺 {cat_name} 即時健康快報：{status_badge}", contents=FlexContainer.from_dict(bubble))


def build_settings_card(cat: dict, recorder_role: str) -> FlexMessage:
    """⚙️ 個人與毛孩參數設定卡片"""
    cat_id = cat["id"]
    cat_name = cat.get("name") or "毛孩"
    bound_status = "✅ 已綁定主人（您目前為主帳號）" if (cat.get("owner_line_id") and recorder_role == "owner") else (
        "🤝 您目前為【代顧保母】身分" if cat.get("owner_line_id") else "⚪ 尚未綁定主人帳號"
    )
    owner_url = get_cat_dashboard_url(cat_id, "owner")

    footer_btns = [
        {"type": "button", "style": "primary", "color": "#2E7D32", "height": "sm", "action": {"type": "message", "label": "🐾 切換照護毛孩", "text": "毛孩列表"}},
        {"type": "button", "style": "secondary", "height": "sm", "action": {"type": "message", "label": "👤 綁定本帳號為主人", "text": "綁定主人"}},
    ]
    if owner_url:
        footer_btns.append({
            "type": "button",
            "style": "primary",
            "color": "#1565C0",
            "height": "sm",
            "action": {"type": "uri", "label": "✏️ 網頁修改體重／目標／醫院參數", "uri": owner_url},
        })

    bubble = {
        "type": "bubble",
        "header": {
            "type": "box",
            "layout": "vertical",
            "backgroundColor": "#37474F",
            "paddingAll": "14px",
            "contents": [
                {"type": "text", "text": "⚙️ 個人與毛孩參數設定", "color": "#CFD8DC", "size": "xs", "weight": "bold"},
                {"type": "text", "text": f"目前對象：{cat_name}", "color": "#FFFFFF", "size": "lg", "weight": "bold", "margin": "xs"},
            ],
        },
        "body": {
            "type": "box",
            "layout": "vertical",
            "spacing": "xs",
            "paddingAll": "14px",
            "contents": [
                {"type": "text", "text": bound_status, "size": "sm", "weight": "bold", "color": "#2E7D32", "wrap": True},
                {"type": "text", "text": f"• 分級：{cat.get('ckd_stage') or '未設定'}｜基準體重：{cat.get('baseline_weight_kg') or '-'} kg", "size": "xs", "color": "#555555", "wrap": True},
                {"type": "text", "text": f"• 每日目標：食量 {cat.get('target_food_g') or '-'}g / 飲水 {cat.get('target_water_ml') or '-'}ml", "size": "xs", "color": "#555555", "wrap": True},
                {"type": "text", "text": f"• 主治醫院：{cat.get('vet_name') or '尚未設定'}", "size": "xs", "color": "#555555", "wrap": True},
                {"type": "text", "text": "💡 若需新增毛孩或調整基準體重、乾濕混餵比例，請點下方按鈕開啟網頁側邊欄編輯。", "size": "xs", "color": "#777777", "margin": "sm", "wrap": True},
            ],
        },
        "footer": {"type": "box", "layout": "vertical", "spacing": "sm", "paddingAll": "12px", "contents": footer_btns},
    }
    return FlexMessage(alt_text="⚙️ 個人與毛孩參數設定", contents=FlexContainer.from_dict(bubble))


def build_contact_vet_card(cat: dict) -> FlexMessage:
    """🏥 連絡動物醫院卡片（主治醫院直撥 ＋ 引導定位找附近醫院）"""
    vet_name = (cat.get("vet_name") or "").strip()
    vet_phone = (cat.get("vet_phone") or "").strip()
    vet_addr = (cat.get("vet_address") or "").strip()
    tel_uri = sanitize_tel_uri(vet_phone)

    body_contents = []
    footer_btns = []

    if vet_name or tel_uri:
        body_contents.append({"type": "text", "text": f"⭐ 主治醫院：{vet_name or '已設定聯絡電話'}", "size": "sm", "weight": "bold", "color": "#C62828", "wrap": True})
        if vet_phone:
            body_contents.append({"type": "text", "text": f"📞 電話：{vet_phone}", "size": "sm", "color": "#333333"})
        if vet_addr:
            body_contents.append({"type": "text", "text": f"📍 地址：{vet_addr}", "size": "xs", "color": "#666666", "wrap": True})
        if tel_uri:
            footer_btns.append({
                "type": "button",
                "style": "primary",
                "color": "#C62828",
                "height": "sm",
                "action": {"type": "uri", "label": f"📞 一鍵撥打 {vet_name or '主治醫院'}"[:40], "uri": tel_uri},
            })
        if vet_name or vet_addr:
            nav_url = f"https://www.google.com/maps/search/?api=1&query={quote((vet_name + ' ' + vet_addr).strip())}"
            footer_btns.append({
                "type": "button",
                "style": "secondary",
                "height": "sm",
                "action": {"type": "uri", "label": "🗺️ 導航至主治醫院", "uri": nav_url},
            })
    else:
        body_contents.append({"type": "text", "text": "尚未設定主治動物醫院（可至儀表板「合作醫院端」填入電話，日後即可一鍵直撥）。", "size": "xs", "color": "#666666", "wrap": True})

    body_contents.append({
        "type": "text",
        "text": "👇 如需搜尋附近其他動物醫院或 24H 急診，請直接點擊下方「📍 找附近醫院」氣泡分享定位！",
        "size": "xs",
        "color": "#1565C0",
        "margin": "md",
        "wrap": True,
    })

    bubble = {
        "type": "bubble",
        "header": {
            "type": "box",
            "layout": "vertical",
            "backgroundColor": "#C62828",
            "paddingAll": "14px",
            "contents": [
                {"type": "text", "text": "🏥 緊急與常規醫療聯絡", "color": "#FFCDD2", "size": "xs", "weight": "bold"},
                {"type": "text", "text": "連絡動物醫院", "color": "#FFFFFF", "size": "lg", "weight": "bold", "margin": "xs"},
            ],
        },
        "body": {"type": "box", "layout": "vertical", "spacing": "xs", "paddingAll": "14px", "contents": body_contents},
    }
    if footer_btns:
        bubble["footer"] = {"type": "box", "layout": "vertical", "spacing": "sm", "paddingAll": "12px", "contents": footer_btns}

    return FlexMessage(alt_text="🏥 連絡動物醫院與定位搜尋", contents=FlexContainer.from_dict(bubble))

def get_all_cats() -> list[dict]:
    res = supabase.table("cats").select("*").order("id", desc=False).execute()
    return res.data or []


def get_active_cat() -> dict:
    cats = get_all_cats()
    if not cats:
        return {"id": 1, "name": "毛孩", "owner_line_id": None, "is_active": True}
    for c in cats:
        if c.get("is_active"):
            return c
    return cats[0]


def notify_owner_on_anomaly(
    line_bot_api: MessagingApi,
    cat: dict,
    recorder_role: str,
    recorder_name: str,
    result: dict,
    source_label: str,
    raw_preview: str = "",
) -> None:
    """異常才推播：當保母回報觸發異常／紅旗時，主動推播通知主人（附醫院一鍵撥號）"""
    owner_line_id = cat.get("owner_line_id")
    if recorder_role != "sitter" or not owner_line_id:
        return
    if not result.get("should_notify_owner"):
        return

    cat_name = cat.get("name", "毛孩")
    alert_summary = result.get("alert_summary") or "偵測到需留意的照護異常"

    lines = [
        "🔔 【RenalCare 異常推播警報】",
        f"🐾 對象：{cat_name}",
        f"👤 回報者：{recorder_name}（代顧保母）",
        f"📌 來源：{source_label}",
        f"⚠️ 異常重點：{alert_summary}",
    ]
    if raw_preview:
        lines.append(f"💬 原始回報：{raw_preview[:100]}")
    lines.append("建議立即查看儀表板、聯繫保母或直接致電主治動物醫院。")

    push_messages = [TextMessage(text="\n".join(lines))]
    action_card = build_action_footer_card(cat, is_urgent=True)
    if action_card:
        push_messages.append(action_card)

    try:
        line_bot_api.push_message_with_http_info(
            PushMessageRequest(to=owner_line_id, messages=push_messages)
        )
    except Exception as e:
        print(f"[Owner Push Notify Error] {e}")


def get_user_context(line_bot_api: MessagingApi, user_id: str | None) -> tuple[str, str, dict]:
    if user_id:
        try:
            line_bot_api.show_loading_animation(
                ShowLoadingAnimationRequest(chat_id=user_id, loading_seconds=30)
            )
        except Exception:
            pass

    display_name = ""
    if user_id:
        try:
            display_name = line_bot_api.get_profile(user_id).display_name
        except Exception:
            pass

    cat = get_active_cat()
    owner_line_id = cat.get("owner_line_id")
    if owner_line_id:
        if user_id == owner_line_id:
            return "owner", display_name or "飼主", cat
        return "sitter", display_name or "代顧保母", cat

    return "owner", display_name or "飼主", cat


def reply_with_quick_reply(
    line_bot_api: MessagingApi,
    reply_token: str,
    messages: list,
    quick_reply: QuickReply | None = None,
) -> None:
    if messages:
        messages[-1].quick_reply = quick_reply or build_default_quick_reply()
    line_bot_api.reply_message_with_http_info(
        ReplyMessageRequest(reply_token=reply_token, messages=messages)
    )


# === FastAPI 路由 ===
@app.api_route("/", methods=["GET", "HEAD"])
def health_check():
    """供 Render 與 UptimeRobot 喚醒與檢查存活"""
    return {"status": "ok", "service": "RenalCare AI LINE Bot"}


@app.get("/cron/check-followups")
def cron_check_followups(
    key: str = Query(default=""),
    force: bool = Query(default=False),
):
    """免費定時回診排程端點（供 cron-job.org 每日呼叫；回診前 3 天與當天自動 LINE 推播）"""
    if CRON_SECRET and key != CRON_SECRET:
        raise HTTPException(status_code=403, detail="Forbidden")

    today_tw = datetime.now(TW_TZ).date()
    cats = get_all_cats()
    sent = []

    with ApiClient(configuration) as api_client:
        line_bot_api = MessagingApi(api_client)
        for cat in cats:
            owner_id = cat.get("owner_line_id")
            f_date = parse_iso_date(cat.get("next_followup_date"))
            if not owner_id or not f_date:
                continue

            days_left = (f_date - today_tw).days
            if force or days_left in (0, 3):
                try:
                    card = build_followup_reminder_card(cat, days_left)
                    line_bot_api.push_message_with_http_info(
                        PushMessageRequest(to=owner_id, messages=[card])
                    )
                    sent.append({"cat": cat.get("name"), "followup_date": f_date.isoformat(), "days_left": days_left})
                except Exception as e:
                    print(f"[Followup Push Error] {e}")

    return {"status": "ok", "checked_date": today_tw.isoformat(), "notified_count": len(sent), "notified": sent}


@app.post("/callback")
async def callback(request: Request, x_line_signature: str = Header(None)):
    body = await request.body()
    body_str = body.decode("utf-8")
    try:
        handler.handle(body_str, x_line_signature)
    except InvalidSignatureError:
        raise HTTPException(status_code=400, detail="Invalid signature")
    return "OK"


# === 事件 1：加入好友歡迎卡片 ===
@handler.add(FollowEvent)
def handle_follow(event: FollowEvent):
    with ApiClient(configuration) as api_client:
        line_bot_api = MessagingApi(api_client)
        cat = get_active_cat()
        reply_with_quick_reply(line_bot_api, event.reply_token, [build_welcome_card(cat)])


# === 事件 2：接收定位 → 免費搜尋附近動物醫院與一鍵撥號 ===
@handler.add(MessageEvent, message=LocationMessageContent)
def handle_location_message(event: MessageEvent):
    lat = event.message.latitude
    lon = event.message.longitude
    user_id = getattr(event.source, "user_id", None)

    with ApiClient(configuration) as api_client:
        line_bot_api = MessagingApi(api_client)
        _, _, cat = get_user_context(line_bot_api, user_id)

        clinics = search_nearby_vets_free(lat, lon, radius_m=5000, limit=4)
        carousel = build_nearby_vets_carousel(lat, lon, clinics, cat)

        intro = (
            f"📍 已為您定位並搜尋方圓 5 公里內的動物醫院（找到 {len(clinics)} 家資料），左右滑動卡片即可直接撥打電話或開啟導航："
            if clinics
            else "📍 已收到您的定位！請左右滑動下方卡片聯繫主治醫院，或直接透過 Google 地圖開啟附近 24H 動物醫院清單："
        )
        reply_with_quick_reply(
            line_bot_api,
            event.reply_token,
            [TextMessage(text=intro), carousel],
        )


# === 事件 3：文字訊息與內建快捷指令 ===
@handler.add(MessageEvent, message=TextMessageContent)
def handle_text_message(event: MessageEvent):
    user_text = event.message.text.strip()
    user_id = getattr(event.source, "user_id", None)

    with ApiClient(configuration) as api_client:
        line_bot_api = MessagingApi(api_client)
        recorder_role, recorder_name, cat = get_user_context(line_bot_api, user_id)
        cat_id = cat["id"]
        cat_name = cat.get("name", "毛孩")

        # 1. 綁定主人
        if user_text in ("/綁定主人", "綁定主人"):
            if user_id:
                supabase.table("cats").update({"owner_line_id": user_id}).neq("id", 0).execute()
                reply_text = (
                    f"✅ 綁定成功！已將您的帳號（{recorder_name}）設為所有毛孩的主人（目前紀錄對象：{cat_name}）。\n"
                    f"之後保母回報遇異常或回診日將屆時，系統都會即時推播通知您！"
                )
            else:
                reply_text = "⚠️ 請在與機器人的「一對一聊天室」傳送「綁定主人」喔！"
            reply_with_quick_reply(line_bot_api, event.reply_token, [TextMessage(text=reply_text)])
            return

        # 2. 查看醫囑與回診排程（含行事曆與一鍵撥號）
        if user_text in ("查看醫囑", "最新醫囑", "醫囑", "/醫囑", "回診", "行事曆"):
            reply_with_quick_reply(line_bot_api, event.reply_token, [build_care_plan_card(cat)])
            return

       # 3. 連絡醫院（主治醫院直撥卡片 ＋ 引導點擊下方定位氣泡）
        if user_text in ("連絡醫院", "聯絡醫院", "附近醫院", "找醫院", "動物醫院", "附近動物醫院", "急診"):
            reply_with_quick_reply(line_bot_api, event.reply_token, [build_contact_vet_card(cat)])
            return

        # 3-1. 確認貓咪現在身體狀況（即時健康快報卡片）
        if user_text in ("身體狀況", "貓咪狀況", "健康快報", "健康狀況", "確認身體狀況"):
            reply_with_quick_reply(line_bot_api, event.reply_token, [build_health_status_card(cat)])
            return

        # 3-2. 設定個人參數
        if user_text in ("個人設定", "設定", "參數設定", "設定個人參數"):
            reply_with_quick_reply(line_bot_api, event.reply_token, [build_settings_card(cat, recorder_role)])
            return

        # 4. Demo 專用：現場測試「定時回診推播卡片」
        if user_text in ("測試回診提醒", "/測試回診提醒"):
            f_date = parse_iso_date(cat.get("next_followup_date"))
            days_left = (f_date - datetime.now(TW_TZ).date()).days if f_date else 3
            reply_with_quick_reply(
                line_bot_api,
                event.reply_token,
                [build_followup_reminder_card(cat, days_left)],
            )
            return

        # 5. 開啟三視角儀表板選單
        if user_text in ("儀表板", "三視角儀表板", "開啟儀表板", "/儀表板"):
            reply_with_quick_reply(line_bot_api, event.reply_token, [build_three_role_dashboard_card(cat)])
            return

        # 6. 拍照辨識指南
        if user_text in ("拍照指南", "怎麼拍", "使用說明", "/help", "help"):
            reply_with_quick_reply(line_bot_api, event.reply_token, [TextMessage(text=build_photo_guide_text())])
            return

        # 7. 毛孩列表
        if user_text in ("/貓咪", "/毛孩", "毛孩列表", "貓咪列表"):
            cats = get_all_cats()
            lines = ["🐾 【已建檔毛孩清單】"]
            for c in cats:
                mark = "🟢（目前對象）" if c["id"] == cat_id else "⚪"
                lines.append(f"{mark} {c['name']}｜{c.get('ckd_stage', 'CKD')}")
            lines.append("\n💡 點選下方氣泡或輸入「切換 貓咪名字」即可切換對象；新增檔案請至儀表板側邊欄！")
            messages = [TextMessage(text="\n".join(lines))]
            action_card = build_action_footer_card(cat, is_urgent=False)
            if action_card:
                messages.append(action_card)
            reply_with_quick_reply(
                line_bot_api,
                event.reply_token,
                messages,
                quick_reply=build_cat_switch_quick_reply(cats),
            )
            return

        # 8. 切換毛孩對象
        if user_text.startswith("切換 ") or user_text.startswith("/切換 ") or user_text.startswith("切換毛孩 "):
            target_name = user_text.split(" ", 1)[1].strip()
            cats = get_all_cats()
            matched = next((c for c in cats if c["name"] == target_name), None) or next(
                (c for c in cats if target_name in c["name"]), None
            )
            if matched:
                supabase.table("cats").update({"is_active": False}).neq("id", 0).execute()
                supabase.table("cats").update({"is_active": True}).eq("id", matched["id"]).execute()
                reply_text = (
                    f"✅ 已將目前紀錄對象切換為「{matched['name']}」（{matched.get('ckd_stage', 'CKD')}）！\n"
                    f"接下來傳送的文字與照片都會歸檔到牠的紀錄中。"
                )
                messages = [TextMessage(text=reply_text)]
                action_card = build_action_footer_card(matched, is_urgent=False)
                if action_card:
                    messages.append(action_card)
            else:
                names = "、".join(c["name"] for c in cats) if cats else "尚無毛孩"
                messages = [TextMessage(text=f"找不到名為「{target_name}」的毛孩喔！目前清單：{names}。")]

            reply_with_quick_reply(line_bot_api, event.reply_token, messages)
            return

        # 9. 保留「保母：」前綴模擬測試支援
        if user_text.startswith("保母：") or user_text.startswith("保母:"):
            recorder_role = "sitter"
            recorder_name = f"{recorder_name}(模擬保母)" if user_id == cat.get("owner_line_id") else recorder_name
            user_text = user_text[3:].strip()

        # 10. 呼叫核心 AI 處理文字紀錄與自由問答
        is_urgent = False
        try:
            result = handle_owner_message(
                cat_id=cat_id,
                user_text=user_text,
                recorder_name=recorder_name,
                recorder_role=recorder_role,
            )
            reply_text = result["reply_text"]
            is_urgent = bool(result.get("guardrail", {}).get("is_red_flag") or result.get("should_notify_owner"))
            notify_owner_on_anomaly(
                line_bot_api=line_bot_api,
                cat=cat,
                recorder_role=recorder_role,
                recorder_name=recorder_name,
                result=result,
                source_label="文字照護回報",
                raw_preview=user_text,
            )
        except Exception as e:
            print(f"[Text Handler Error] {e}")
            reply_text = "🐾 收到您的訊息！目前 AI 雲端伺服器暫時尖峰忙碌，請稍候 10 秒再試一次。"

        messages = [TextMessage(text=reply_text)]
        action_card = build_action_footer_card(cat, is_urgent=is_urgent)
        if action_card:
            messages.append(action_card)

        reply_with_quick_reply(line_bot_api, event.reply_token, messages)


# === 事件 4：多模態圖片自動分流 ===
@handler.add(MessageEvent, message=ImageMessageContent)
def handle_line_image(event: MessageEvent):
    user_id = getattr(event.source, "user_id", None)

    with ApiClient(configuration) as api_client:
        line_bot_api = MessagingApi(api_client)
        line_bot_blob_api = MessagingApiBlob(api_client)
        recorder_role, recorder_name, cat = get_user_context(line_bot_api, user_id)
        cat_id = cat["id"]

        is_urgent = False
        try:
            image_bytes = bytes(line_bot_blob_api.get_message_content(event.message.id))
            result = handle_image_message(
                cat_id=cat_id,
                image_bytes=image_bytes,
                recorder_name=recorder_name,
                recorder_role=recorder_role,
            )
            reply_text = result["reply_text"]
            is_urgent = bool(result.get("should_notify_owner"))

            img_label_map = {
                "blood_test": "全套血檢報告拍照",
                "cat_gum_check": "牙齦健康拍照",
                "cat_body_check": "體態 BCS 拍照",
                "pet_food_label": "罐頭成分掃雷",
                "other": "一般照片",
            }
            notify_owner_on_anomaly(
                line_bot_api=line_bot_api,
                cat=cat,
                recorder_role=recorder_role,
                recorder_name=recorder_name,
                result=result,
                source_label=img_label_map.get(result.get("image_type", "other"), "照片回報"),
            )
        except Exception as e:
            print(f"[Image Handler Error] {e}")
            reply_text = "📷 圖片收到囉！但目前 AI 影像辨識伺服器暫時忙碌，請確認照片文字清晰，稍候幾秒再重傳一次試試看。"

        messages = [TextMessage(text=reply_text)]
        action_card = build_action_footer_card(cat, is_urgent=is_urgent)
        if action_card:
            messages.append(action_card)

        reply_with_quick_reply(line_bot_api, event.reply_token, messages)