import json
import math
import os
import re
import secrets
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
    PostbackAction,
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
    JoinEvent,
    LocationMessageContent,
    MessageEvent,
    PostbackEvent,
    TextMessageContent,
)
from core_ai import check_red_flags, handle_image_message, handle_owner_message, supabase

load_dotenv()

app = FastAPI(title="RenalCare AI LINE Bot (Multi-Tenant)")

LINE_CHANNEL_SECRET = os.getenv("LINE_CHANNEL_SECRET", "").strip()
LINE_CHANNEL_ACCESS_TOKEN = os.getenv("LINE_CHANNEL_ACCESS_TOKEN", "").strip()
DASHBOARD_URL = os.getenv("DASHBOARD_URL", "").strip()
LIFF_URL = os.getenv("LIFF_URL", "").strip()  # 選填：設定後在 LINE 內以原生視窗開啟儀表板
CRON_SECRET = os.getenv("CRON_SECRET", "").strip()

handler = WebhookHandler(LINE_CHANNEL_SECRET)
configuration = Configuration(access_token=LINE_CHANNEL_ACCESS_TOKEN)

TW_TZ = timezone(timedelta(hours=8))

# 群組防吵關鍵字（只有在符合照護紀錄、急症或明確指令時才回應，平常閒聊保持安靜）
GROUP_TRIGGER_KEYWORDS = (
    "體重", "食量", "飲水", "喝水", "吃了", "沒吃", "不吃", "拒食", "乾糧", "濕糧", "罐頭",
    "吐", "嘔吐", "拉肚子", "軟便", "沒尿", "血尿", "亂尿", "牙齦", "血檢", "抽血",
    "皮下", "喘", "癱軟", "痙攣", "抽搐", "紅旗", "血磷", "肌酸酐", "貧血",
)
GROUP_UNIT_PATTERN = re.compile(r"\d+(?:\.\d+)?\s*(?:g|克|ml|cc|kg|公斤|包|罐)", re.IGNORECASE)
GROUP_EXACT_COMMANDS = {
    "查看醫囑", "最新醫囑", "醫囑", "/醫囑", "回診", "行事曆",
    "身體狀況", "貓咪狀況", "健康快報", "健康狀況", "確認身體狀況",
    "儀表板", "三視角儀表板", "開啟儀表板", "/儀表板",
    "連絡醫院", "聯絡醫院", "附近醫院", "找醫院", "動物醫院", "急診",
    "拍照指南", "怎麼拍", "使用說明", "/help", "help",
    "個人設定", "設定", "參數設定", "測試回診提醒", "解除群組綁定",
}


# ==============================================================================
# 共用工具：電話清洗、安全 Token 簽發、Google 行事曆、OSM 免費附近醫院搜尋
# ==============================================================================
def sanitize_tel_uri(phone: str | None) -> str:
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


def parse_iso_dt(val) -> datetime | None:
    if not val:
        return None
    try:
        return datetime.fromisoformat(str(val).replace("Z", "+00:00"))
    except Exception:
        return None


def issue_access_token(cat_id: int, target_role: str, issuer_line_id: str, hours: int = 24) -> str:
    """簽發防越權隨機限時 Token（若已有足夠效期的同角色憑證則複用以節省寫入）"""
    now_utc = datetime.now(timezone.utc)
    min_valid = now_utc + timedelta(hours=min(6, max(1, hours // 4)))

    try:
        existing = (
            supabase.table("handoff_tokens")
            .select("token, expires_at")
            .eq("cat_id", cat_id)
            .eq("target_role", target_role)
            .eq("issuer_line_id", issuer_line_id or "")
            .order("created_at", desc=True)
            .limit(3)
            .execute()
            .data
            or []
        )
        for row in existing:
            exp = parse_iso_dt(row.get("expires_at"))
            if exp and exp > min_valid and not str(row.get("token", "")).startswith("INV-"):
                return row["token"]
    except Exception as e:
        print(f"[Token Reuse Warning] {e}")

    token = secrets.token_urlsafe(24)
    expires_at = (now_utc + timedelta(hours=hours)).isoformat()
    try:
        supabase.table("handoff_tokens").insert({
            "token": token,
            "cat_id": cat_id,
            "target_role": target_role,
            "issuer_line_id": issuer_line_id or "",
            "expires_at": expires_at,
        }).execute()
    except Exception as e:
        print(f"[Token Insert Error] {e}")
    return token


def build_tokenized_dashboard_url(
    cat_id: int,
    role: str,
    issuer_line_id: str,
    hours: int | None = None,
    prefer_liff: bool = True,
) -> str:
    """組裝帶安全 Token 的儀表板網址（有設 LIFF_URL 時優先於 LINE 內原生彈出）"""
    base = LIFF_URL if (prefer_liff and LIFF_URL.startswith("https://liff.line.me/")) else DASHBOARD_URL
    if not base.startswith("https://"):
        return ""
    ttl = hours if hours is not None else (168 if role == "owner" else 24)
    token = issue_access_token(cat_id=cat_id, target_role=role, issuer_line_id=issuer_line_id, hours=ttl)
    sep = "&" if "?" in base else "?"
    return f"{base}{sep}token={token}"


def issue_invite_code(cat_id: int, role: str, issuer_line_id: str) -> str:
    """簽發 24 小時有效的 6 碼保母／家人授權邀請碼"""
    code = f"{secrets.randbelow(900000) + 100000}"
    token = f"INV-{code}"
    expires_at = (datetime.now(timezone.utc) + timedelta(hours=24)).isoformat()
    supabase.table("handoff_tokens").upsert({
        "token": token,
        "cat_id": cat_id,
        "target_role": f"invite_{role}",
        "issuer_line_id": issuer_line_id,
        "expires_at": expires_at,
    }).execute()
    return code


def build_google_calendar_url(cat: dict) -> str:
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
    # 行事曆在外部 App 開啟，故用一般 DASHBOARD_URL 附 7 天效期醫院 SOAP 憑證
    vet_url = build_tokenized_dashboard_url(
        cat_id=cat["id"],
        role="vet",
        issuer_line_id=cat.get("owner_line_id") or "",
        hours=168,
        prefer_liff=False,
    )

    details_lines = [
        f"毛孩：{cat_name}（{cat.get('ckd_stage') or 'CKD'}）",
        f"主治醫院：{vet_name or '未指定'} {('(' + vet_phone + ')') if vet_phone else ''}".strip(),
        f"診後醫囑：\n{(cat.get('vet_care_plan') or '定期追蹤腎臟與共病指標').strip()}",
    ]
    if vet_url:
        details_lines.append(f"\n醫院端 30 秒 SOAP 報告（已過濾私人情緒）：{vet_url}")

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
        headers={"User-Agent": "RenalCareAI-Demo/2.0"},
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
            or "".join(tags.get(k, "") for k in ("addr:city", "addr:district", "addr:street", "addr:housenumber"))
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


# ==============================================================================
# 多租戶資料隔離與評審沙盒建立
# ==============================================================================
def get_accessible_cats(user_id: str | None) -> list[dict]:
    """嚴格依 user_id 取得該用戶擁有（owner）或受授權（cat_members）的毛孩清單"""
    if not user_id:
        return []

    owned = (
        supabase.table("cats")
        .select("*")
        .eq("owner_line_id", user_id)
        .order("id", desc=False)
        .execute()
        .data
        or []
    )
    result = []
    seen_ids = set()
    for c in owned:
        c["_role"] = "owner"
        result.append(c)
        seen_ids.add(c["id"])

    try:
        memberships = (
            supabase.table("cat_members")
            .select("cat_id, role")
            .eq("line_user_id", user_id)
            .execute()
            .data
            or []
        )
        extra_roles = {m["cat_id"]: m.get("role", "sitter") for m in memberships if m["cat_id"] not in seen_ids}
        if extra_roles:
            shared_cats = (
                supabase.table("cats")
                .select("*")
                .in_("id", list(extra_roles.keys()))
                .order("id", desc=False)
                .execute()
                .data
                or []
            )
            for sc in shared_cats:
                sc["_role"] = extra_roles.get(sc["id"], "sitter")
                result.append(sc)
    except Exception as e:
        print(f"[Membership Lookup Warning] {e}")

    return result


def set_user_active_cat(user_id: str, cat_id: int) -> None:
    if not user_id:
        return
    try:
        supabase.table("user_preferences").upsert({
            "line_user_id": user_id,
            "active_cat_id": cat_id,
            "updated_at": datetime.now(timezone.utc).isoformat(),
        }).execute()
    except Exception as e:
        print(f"[User Preference Warning] {e}")


def get_user_active_cat(user_id: str | None) -> tuple[dict | None, str]:
    cats = get_accessible_cats(user_id)
    if not cats:
        return None, "owner"

    pref_cat_id = None
    if user_id:
        try:
            pref = (
                supabase.table("user_preferences")
                .select("active_cat_id")
                .eq("line_user_id", user_id)
                .limit(1)
                .execute()
                .data
            )
            if pref:
                pref_cat_id = pref[0].get("active_cat_id")
        except Exception:
            pass

    selected = next((c for c in cats if c["id"] == pref_cat_id), None) or cats[0]
    if user_id and selected["id"] != pref_cat_id:
        set_user_active_cat(user_id, selected["id"])
    return selected, selected.get("_role", "owner")


def get_group_bound_cat(group_id: str) -> dict | None:
    res = (
        supabase.table("cats")
        .select("*")
        .eq("bound_group_id", group_id)
        .limit(1)
        .execute()
        .data
        or []
    )
    return res[0] if res else None


def seed_sandbox_cat_for_user(user_id: str) -> dict:
    """為單一用戶／評審建立專屬隔離的 14 天臨床示範沙盒貓（互不干擾）"""
    now_tw = datetime.now(TW_TZ)
    today = now_tw.date()

    existing = (
        supabase.table("cats")
        .select("*")
        .eq("owner_line_id", user_id)
        .eq("name", "咪醬(體驗版)")
        .limit(1)
        .execute()
        .data
        or []
    )

    profile = {
        "name": "咪醬(體驗版)",
        "age_years": 14,
        "ckd_stage": "IRIS Stage 2",
        "baseline_weight_kg": 4.20,
        "target_food_g": 155,
        "target_water_ml": 210,
        "notes": "輕度非再生性貧血追蹤中（HCT 27.2%）、偶發輕微牙齦紅腫、偏好溫熱泥狀濕糧",
        "vet_name": "安心貓專科動物醫院（示範）",
        "vet_phone": "02-2960-8899",
        "vet_address": "新北市板橋區示範路一段 100 號",
        "next_followup_date": (today + timedelta(days=3)).isoformat(),
        "vet_care_plan": (
            "【營養策略】標準腎臟處方乾濕混餵（每日目標：食量 155g／水分 210ml）\n"
            "【醫師追蹤指示】建議每日 1.5 包腎處方濕糧搭配 25g 乾糧以維持熱量與水分；"
            "下次回診複查血磷、HCT 與血鉀，若連續 24 小時拒食或牙齦偏白請立即致電本院。"
        ),
        "owner_line_id": user_id,
        "is_active": True,
    }

    if existing:
        cat_id = existing[0]["id"]
        supabase.table("cats").update(profile).eq("id", cat_id).execute()
        supabase.table("daily_logs").delete().eq("cat_id", cat_id).execute()
        supabase.table("medical_records").delete().eq("cat_id", cat_id).execute()
        cat = {**existing[0], **profile}
    else:
        cat = supabase.table("cats").insert(profile).execute().data[0]
        cat_id = cat["id"]

    # 寫入 3 次跨系統血檢（4 個月前 → 2 個月前 → 7 天前）
    blood_tests = [
        {
            "cat_id": cat_id,
            "test_date": (today - timedelta(days=120)).isoformat(),
            "panel_type": "comprehensive",
            "bun": 31.5, "crea": 2.05, "sdma": 18.0, "phosphorus": 4.1,
            "extra_metrics": {"hct_pct": 33.8, "hgb_g_dl": 11.2, "wbc_k_ul": 9.6, "fsaa_ug_ml": 1.4, "potassium_meq_l": 4.1, "alt_u_l": 54.0},
        },
        {
            "cat_id": cat_id,
            "test_date": (today - timedelta(days=60)).isoformat(),
            "panel_type": "comprehensive",
            "bun": 35.2, "crea": 2.28, "sdma": 21.0, "phosphorus": 4.5,
            "extra_metrics": {"hct_pct": 29.6, "hgb_g_dl": 9.8, "wbc_k_ul": 12.1, "fsaa_ug_ml": 3.2, "potassium_meq_l": 3.7, "alt_u_l": 58.0},
        },
        {
            "cat_id": cat_id,
            "test_date": (today - timedelta(days=7)).isoformat(),
            "panel_type": "comprehensive",
            "bun": 38.6, "crea": 2.45, "sdma": 22.0, "phosphorus": 4.8,
            "extra_metrics": {"hct_pct": 27.2, "hgb_g_dl": 8.9, "wbc_k_ul": 15.4, "fsaa_ug_ml": 6.2, "potassium_meq_l": 3.4, "alt_u_l": 63.0},
        },
    ]
    supabase.table("medical_records").insert(blood_tests).execute()

    # 寫入 14 天連貫照護日誌（含飼主情緒、保母紀錄、牙齦與 BCS 觀察）
    daily_story = [
        (13, 20, "飼主", "owner", 155, 205, 4.18, "今日食慾穩定，濕糧溫熱後全部吃光。"),
        (12, 21, "飼主", "owner", 150, 195, None, "排尿量正常，精神不錯有主動跳上沙發。"),
        (11, 20, "飼主", "owner", 148, 200, 4.16, "乾濕混餵接受度高，晚間多喝了流動飲水機的水。"),
        (10, 19, "飼主", "owner", 142, 190, None, "這兩天覺得牠比較常睡覺，心裡有點焦慮怕腎指數又升高。"),
        (9, 20, "飼主", "owner", 145, 205, 4.15, "[影像-體態 BCS 觀察] 4/9 略偏瘦、脊椎兩側肌肉微薄｜常規紀錄"),
        (8, 21, "飼主", "owner", 138, 185, None, "晚餐吃比較慢，咀嚼時稍微甩頭，打算明後天拍牙齦看看。"),
        (7, 18, "飼主", "owner", 130, 180, 4.12, "剛帶去醫院抽完血檢，回家壓力有點大躲在床底一小時，好心疼。"),
        (6, 20, "飼主", "owner", 140, 195, None, "醫師提醒血磷微高且輕微貧血，開始嚴格控制濕糧補水比例。"),
        (5, 19, "飼主", "owner", 135, 190, 4.10, "[影像-牙齦健康觀察] pale_or_white｜自然光下略偏淡粉紅，持續搭配 HCT 追蹤"),
        (4, 20, "保母小陳", "sitter", 125, 175, None, "主人出差第一天，已依 SOP 加溫濕糧，分三次少量餵食。"),
        (3, 19, "保母小陳", "sitter", 105, 165, 4.06, "傍晚吐了一小口透明胃液，已先撤食觀察兩小時並同步回報主人。"),
        (2, 20, "保母小陳", "sitter", 132, 185, None, "今日無再嘔吐，改餵泥狀溫熱濕糧後食慾明顯回升，排尿正常。"),
        (1, 20, "飼主", "owner", 145, 200, 4.07, "出差回來了，感謝保母即時回報！咪醬今天黏人很多，食量回穩。"),
        (0, 18, "飼主", "owner", 150, 210, 4.08, "依乾濕混餵試算份量餵食，精神與排尿穩定，準備 3 天後回診複查。"),
    ]
    log_rows = []
    for days_ago, hour, rec_name, rec_role, food, water, weight, note in daily_story:
        ts = (now_tw - timedelta(days=days_ago)).replace(hour=hour, minute=15, second=0, microsecond=0)
        log_rows.append({
            "cat_id": cat_id,
            "timestamp": ts.isoformat(),
            "recorder_name": rec_name,
            "recorder_role": rec_role,
            "food_g": food,
            "water_ml": water,
            "weight_kg": weight,
            "mood_note": note,
        })
    supabase.table("daily_logs").insert(log_rows).execute()

    set_user_active_cat(user_id, cat_id)
    cat["_role"] = "owner"
    return cat


# ==============================================================================
# Quick Reply 元件
# ==============================================================================
def build_default_quick_reply() -> QuickReply:
    return QuickReply(
        items=[
            QuickReplyItem(action=LocationAction(label="📍 找附近醫院")),
            QuickReplyItem(action=MessageAction(label="🩺 身體狀況", text="身體狀況")),
            QuickReplyItem(action=MessageAction(label="📋 醫囑與行事曆", text="行事曆")),
            QuickReplyItem(action=MessageAction(label="🏥 三視角儀表板", text="儀表板")),
            QuickReplyItem(action=MessageAction(label="⚙️ 個人設定", text="個人設定")),
        ]
    )


def build_onboarding_quick_reply() -> QuickReply:
    return QuickReply(
        items=[
            QuickReplyItem(action=PostbackAction(label="🎮 一鍵載入體驗貓", data="create_sandbox")),
            QuickReplyItem(action=MessageAction(label="🐾 快速建檔教學", text="建檔")),
            QuickReplyItem(action=LocationAction(label="📍 找附近醫院")),
            QuickReplyItem(action=MessageAction(label="📷 拍照指南", text="拍照指南")),
        ]
    )


def build_cat_switch_quick_reply(cats: list[dict]) -> QuickReply:
    items = [
        QuickReplyItem(action=MessageAction(label=f"切換 {c['name']}"[:20], text=f"切換 {c['name']}"))
        for c in cats[:9]
    ]
    items.append(QuickReplyItem(action=MessageAction(label="➕ 新增毛孩", text="建檔")))
    items.append(QuickReplyItem(action=LocationAction(label="📍 找附近醫院")))
    return QuickReply(items=items[:13])


# ==============================================================================
# Flex Message 卡片建構區
# ==============================================================================
def build_onboarding_card() -> FlexMessage:
    """新用戶／評審專屬歡迎與獨立空間引導卡片"""
    bubble = {
        "type": "bubble",
        "header": {
            "type": "box",
            "layout": "vertical",
            "backgroundColor": "#1B5E20",
            "paddingAll": "16px",
            "contents": [
                {"type": "text", "text": "🐾 RenalCare AI", "color": "#FFFFFF", "size": "xl", "weight": "bold"},
                {"type": "text", "text": "多租戶隱私隔離・高齡腎貓協同照護平台", "color": "#C8E6C9", "size": "xs", "margin": "xs", "wrap": True},
            ],
        },
        "body": {
            "type": "box",
            "layout": "vertical",
            "spacing": "sm",
            "paddingAll": "14px",
            "contents": [
                {"type": "text", "text": "歡迎使用！為保護隱私，每位使用者的毛孩資料皆完全獨立隔離。請選擇開始方式：", "size": "sm", "color": "#333333", "wrap": True},
                {"type": "text", "text": "🎮 評審／首次試用：點下方按鈕立刻生成「專屬 14 天示範貓沙盒」，免建檔直接體驗全功能。", "size": "xs", "color": "#555555", "wrap": True},
                {"type": "text", "text": "🐾 正式飼主建檔：直接輸入「建檔 橘子 12歲 4.2kg」即可建立自己的毛孩。", "size": "xs", "color": "#555555", "wrap": True},
                {"type": "text", "text": "🤝 代顧保母加入：輸入主人給您的 6 碼邀請碼，例如「加入 839201」。", "size": "xs", "color": "#555555", "wrap": True},
            ],
        },
        "footer": {
            "type": "box",
            "layout": "vertical",
            "spacing": "sm",
            "paddingAll": "12px",
            "contents": [
                {"type": "button", "style": "primary", "color": "#2E7D32", "height": "sm", "action": {"type": "postback", "label": "🎮 一鍵載入 14 天體驗貓（沙盒）", "data": "create_sandbox"}},
                {"type": "button", "style": "primary", "color": "#1565C0", "height": "sm", "action": {"type": "message", "label": "🐾 立即建立我的毛孩", "text": "建檔"}},
                {"type": "button", "style": "secondary", "height": "sm", "action": {"type": "message", "label": "📷 查看拍照辨識指南", "text": "拍照指南"}},
            ],
        },
    }
    return FlexMessage(alt_text="歡迎使用 RenalCare AI！請載入體驗沙盒或建立毛孩檔案", contents=FlexContainer.from_dict(bubble))


def build_action_footer_card(cat: dict, user_id: str, role: str, is_urgent: bool = False) -> FlexMessage | None:
    cat_id = cat["id"]
    cat_name = cat.get("name") or "毛孩"
    dash_role = "sitter" if role == "sitter" else "owner"
    dash_url = build_tokenized_dashboard_url(cat_id, dash_role, user_id)
    tel_uri = sanitize_tel_uri(cat.get("vet_phone"))
    vet_name = (cat.get("vet_name") or "主治醫院").strip()

    buttons = []
    if is_urgent and tel_uri:
        buttons.append({
            "type": "button",
            "style": "primary",
            "color": "#C62828",
            "height": "sm",
            "action": {"type": "uri", "label": f"📞 立即致電 {vet_name}"[:40], "uri": tel_uri},
        })
    if dash_url:
        label = f"🤝 開啟「{cat_name}」保母 SOP" if dash_role == "sitter" else f"📊 開啟「{cat_name}」專屬儀表板"
        buttons.append({
            "type": "button",
            "style": "primary",
            "color": "#EF6C00" if dash_role == "sitter" else "#2E7D32",
            "height": "sm",
            "action": {"type": "uri", "label": label[:40], "uri": dash_url},
        })
    if not buttons:
        return None

    bubble = {
        "type": "bubble",
        "size": "kilo",
        "body": {"type": "box", "layout": "vertical", "spacing": "sm", "paddingAll": "10px", "contents": buttons},
    }
    return FlexMessage(alt_text=f"開啟 {cat_name} 照護功能", contents=FlexContainer.from_dict(bubble))


def build_three_role_dashboard_card(cat: dict, user_id: str, role: str) -> FlexMessage | TextMessage:
    """三視角安全憑證卡片（依角色隔離權限；保母僅能開啟保母 SOP）"""
    cat_id = cat["id"]
    cat_name = cat.get("name") or "毛孩"
    stage = cat.get("ckd_stage") or "CKD"

    sitter_url = build_tokenized_dashboard_url(cat_id, "sitter", user_id, hours=24)
    if not sitter_url:
        return TextMessage(text="⚠️ 尚未設定公開儀表板網址（DASHBOARD_URL）。")

    buttons = []
    if role in ("owner", "family"):
        owner_url = build_tokenized_dashboard_url(cat_id, "owner", user_id, hours=168)
        vet_url = build_tokenized_dashboard_url(cat_id, "vet", user_id, hours=24)
        buttons.extend([
            {"type": "button", "style": "primary", "color": "#2E7D32", "height": "sm", "margin": "md", "action": {"type": "uri", "label": "👤 飼主端｜趨勢與乾濕混餵", "uri": owner_url}},
            {"type": "button", "style": "primary", "color": "#1565C0", "height": "sm", "action": {"type": "uri", "label": "🏥 醫院端｜24H 隱私過濾 SOAP", "uri": vet_url}},
            {"type": "button", "style": "primary", "color": "#EF6C00", "height": "sm", "action": {"type": "uri", "label": "🤝 保母端｜24H 低壓力 SOP", "uri": sitter_url}},
        ])
        subtitle = "已簽發專屬防越權 Token，請選擇開啟視角："
    else:
        buttons.append({"type": "button", "style": "primary", "color": "#EF6C00", "height": "sm", "margin": "md", "action": {"type": "uri", "label": "🤝 開啟保母端低壓力 SOP", "uri": sitter_url}})
        subtitle = "🔒 隱私隔離模式：代顧保母僅可存取專屬低壓力照護 SOP 視角。"

    bubble = {
        "type": "bubble",
        "header": {
            "type": "box",
            "layout": "vertical",
            "backgroundColor": "#1B5E20",
            "paddingAll": "14px",
            "contents": [
                {"type": "text", "text": "🔒 RenalCare AI 安全儀表板", "color": "#C8E6C9", "size": "xs", "weight": "bold"},
                {"type": "text", "text": f"🐾 {cat_name}｜{stage}", "color": "#FFFFFF", "size": "lg", "weight": "bold", "margin": "xs", "wrap": True},
            ],
        },
        "body": {
            "type": "box",
            "layout": "vertical",
            "spacing": "sm",
            "paddingAll": "14px",
            "contents": [{"type": "text", "text": subtitle, "size": "xs", "color": "#555555", "wrap": True}] + buttons,
        },
    }
    return FlexMessage(alt_text=f"開啟 {cat_name} 安全協同儀表板", contents=FlexContainer.from_dict(bubble))


def build_care_plan_card(cat: dict, user_id: str, role: str) -> FlexMessage:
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
        "可開啟「醫院端」更新營養策略、電話與回診日期，儲存後將即時同步至此。"
    )

    footer_buttons = []
    if gcal_url:
        footer_buttons.append({"type": "button", "style": "primary", "color": "#0277BD", "height": "sm", "action": {"type": "uri", "label": "📅 加入 Google 行事曆提醒", "uri": gcal_url}})
    if tel_uri:
        footer_buttons.append({"type": "button", "style": "primary", "color": "#C62828", "height": "sm", "action": {"type": "uri", "label": f"📞 撥打 {vet_name}"[:40], "uri": tel_uri}})
    dash_role = "sitter" if role == "sitter" else "owner"
    dash_url = build_tokenized_dashboard_url(cat_id, dash_role, user_id)
    if dash_url:
        footer_buttons.append({"type": "button", "style": "secondary", "height": "sm", "action": {"type": "uri", "label": "📊 開啟儀表板與乾濕混餵", "uri": dash_url}})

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
        "body": {
            "type": "box",
            "layout": "vertical",
            "paddingAll": "14px",
            "contents": [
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
            ],
        },
    }
    if footer_buttons:
        bubble["footer"] = {"type": "box", "layout": "vertical", "spacing": "sm", "paddingAll": "12px", "contents": footer_buttons}

    return FlexMessage(alt_text=f"{cat_name} 最新醫囑與回診排程", contents=FlexContainer.from_dict(bubble))


def build_health_status_card(cat: dict, user_id: str, role: str) -> FlexMessage:
    """🩺 確認貓咪現在身體狀況：體重、飲食、跨系統血檢與紅旗護欄"""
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
        extra = json.loads(raw_extra) if isinstance(raw_extra, str) and raw_extra.strip() else (raw_extra if isinstance(raw_extra, dict) else {})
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
        footer_btns.append({"type": "button", "style": "primary", "color": "#C62828", "height": "sm", "action": {"type": "uri", "label": f"📞 立即致電 {vet_name}"[:40], "uri": tel_uri}})
    dash_role = "sitter" if role == "sitter" else "owner"
    dash_url = build_tokenized_dashboard_url(cat_id, dash_role, user_id)
    if dash_url:
        footer_btns.append({"type": "button", "style": "primary", "color": "#2E7D32", "height": "sm", "action": {"type": "uri", "label": "📊 查看完整趨勢與共病圖表", "uri": dash_url}})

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
        bubble["footer"] = {"type": "box", "layout": "vertical", "spacing": "sm", "paddingAll": "12px", "contents": footer_btns}

    return FlexMessage(alt_text=f"🩺 {cat_name} 即時健康快報：{status_badge}", contents=FlexContainer.from_dict(bubble))


def build_settings_card(cat: dict, user_id: str, role: str) -> FlexMessage:
    """⚙️ 個人與毛孩參數設定卡片（含 6 碼邀請保母、切換毛孩、載入沙盒、安全網頁編輯）"""
    cat_id = cat["id"]
    cat_name = cat.get("name") or "毛孩"
    role_label = {"owner": "👤 主人（完整權限）", "family": "🏡 協同家人", "sitter": "🤝 代顧保母（隱私隔離）"}.get(role, "👤 使用者")
    group_status = "已綁定群組" if (cat.get("bound_group_id") or "").strip() else "尚未綁定群組"

    footer_btns = [
        {"type": "button", "style": "primary", "color": "#2E7D32", "height": "sm", "action": {"type": "message", "label": "🐾 切換／查看我的毛孩", "text": "毛孩列表"}},
    ]
    if role == "owner":
        footer_btns.append({"type": "button", "style": "primary", "color": "#EF6C00", "height": "sm", "action": {"type": "postback", "label": "🤝 產生 6 碼保母邀請碼", "data": f"invite_sitter|{cat_id}"}})
        footer_btns.append({"type": "button", "style": "primary", "color": "#1565C0", "height": "sm", "action": {"type": "postback", "label": "🏥 產生 24H 醫院 SOAP 連結", "data": f"share_vet|{cat_id}"}})
        owner_url = build_tokenized_dashboard_url(cat_id, "owner", user_id)
        if owner_url:
            footer_btns.append({"type": "button", "style": "secondary", "height": "sm", "action": {"type": "uri", "label": "✏️ 網頁編輯參數與成員權限", "uri": owner_url}})
    else:
        footer_btns.append({"type": "button", "style": "secondary", "height": "sm", "action": {"type": "message", "label": "➕ 建立我自己的毛孩", "text": "建檔"}})

    bubble = {
        "type": "bubble",
        "header": {
            "type": "box",
            "layout": "vertical",
            "backgroundColor": "#37474F",
            "paddingAll": "14px",
            "contents": [
                {"type": "text", "text": "⚙️ 個人與協同權限設定", "color": "#CFD8DC", "size": "xs", "weight": "bold"},
                {"type": "text", "text": f"目前對象：{cat_name}", "color": "#FFFFFF", "size": "lg", "weight": "bold", "margin": "xs", "wrap": True},
            ],
        },
        "body": {
            "type": "box",
            "layout": "vertical",
            "spacing": "xs",
            "paddingAll": "14px",
            "contents": [
                {"type": "text", "text": f"身分：{role_label}", "size": "sm", "weight": "bold", "color": "#2E7D32"},
                {"type": "text", "text": f"• 分級：{cat.get('ckd_stage') or '未設定'}｜基準體重：{cat.get('baseline_weight_kg') or '-'} kg", "size": "xs", "color": "#555555", "wrap": True},
                {"type": "text", "text": f"• 每日目標：食量 {cat.get('target_food_g') or '-'}g / 飲水 {cat.get('target_water_ml') or '-'}ml", "size": "xs", "color": "#555555", "wrap": True},
                {"type": "text", "text": f"• 主治醫院：{cat.get('vet_name') or '尚未設定'}", "size": "xs", "color": "#555555", "wrap": True},
                {"type": "text", "text": f"• 群組協同：{group_status}（把 Bot 拉進群組並打「綁定群組 {cat_name}」）", "size": "xs", "color": "#777777", "wrap": True},
            ],
        },
        "footer": {"type": "box", "layout": "vertical", "spacing": "sm", "paddingAll": "12px", "contents": footer_btns},
    }
    return FlexMessage(alt_text="⚙️ 個人與協同權限設定", contents=FlexContainer.from_dict(bubble))


def build_contact_vet_card(cat: dict | None) -> FlexMessage:
    """🏥 連絡動物醫院卡片（尚未設定醫生時直接引導免費定位搜尋）"""
    vet_name = (cat.get("vet_name") or "").strip() if cat else ""
    vet_phone = (cat.get("vet_phone") or "").strip() if cat else ""
    vet_addr = (cat.get("vet_address") or "").strip() if cat else ""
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
            footer_btns.append({"type": "button", "style": "primary", "color": "#C62828", "height": "sm", "action": {"type": "uri", "label": f"📞 一鍵撥打 {vet_name or '主治醫院'}"[:40], "uri": tel_uri}})
        if vet_name or vet_addr:
            nav_url = f"https://www.google.com/maps/search/?api=1&query={quote((vet_name + ' ' + vet_addr).strip())}"
            footer_btns.append({"type": "button", "style": "secondary", "height": "sm", "action": {"type": "uri", "label": "🗺️ 導航至主治醫院", "uri": nav_url}})
    else:
        body_contents.append({"type": "text", "text": "尚未設定主治動物醫院！免手動打字，直接點擊下方「📍 找附近醫院」傳送定位，即可立刻搜尋最近醫院並一鍵設為主治。", "size": "sm", "color": "#444444", "wrap": True})

    body_contents.append({"type": "text", "text": "👇 點擊下方「📍 找附近醫院」氣泡可即時定位搜尋附近動物醫院與 24H 急診：", "size": "xs", "color": "#1565C0", "margin": "md", "wrap": True})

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


def build_nearby_vets_carousel(lat: float, lon: float, clinics: list[dict], cat: dict | None) -> FlexMessage:
    """附近動物醫院橫向卡片（含一鍵撥號、導航與 ⭐ 一鍵設為主治動物醫院）"""
    bubbles = []

    if cat:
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

    for c in clinics:
        c_tel = sanitize_tel_uri(c.get("phone"))
        nav_url = f"https://www.google.com/maps/search/?api=1&query={quote(c['name'])}&center={c['lat']},{c['lon']}"
        direct_nav = f"https://www.google.com/maps/dir/?api=1&destination={c['lat']},{c['lon']}"

        footer_btns = []
        if c_tel:
            footer_btns.append({"type": "button", "style": "primary", "color": "#2E7D32", "height": "sm", "action": {"type": "uri", "label": f"📞 撥打 {c['phone']}"[:40], "uri": c_tel}})
        else:
            footer_btns.append({"type": "button", "style": "primary", "color": "#1565C0", "height": "sm", "action": {"type": "uri", "label": "📞 查電話與營業狀態", "uri": nav_url}})
        footer_btns.append({"type": "button", "style": "secondary", "height": "sm", "action": {"type": "uri", "label": "🗺️ 立即導航前往", "uri": direct_nav}})

        # 一鍵設為主治動物醫院（Postback 不洗版）
        safe_n = c["name"].replace("|", " ").replace("\n", " ")[:35]
        safe_p = (c.get("phone") or "").replace("|", " ").replace("\n", " ")[:25]
        safe_a = (c.get("address") or "").replace("|", " ").replace("\n", " ")[:55]
        if "請點擊下方地圖導航" in safe_a:
            safe_a = ""
        footer_btns.append({
            "type": "button",
            "style": "link",
            "height": "sm",
            "action": {"type": "postback", "label": "⭐ 設為主治動物醫院", "data": f"set_vet|{safe_n}|{safe_p}|{safe_a}"},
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
            "contents": [{"type": "text", "text": "若為夜間急診或想確認目前即時營業狀態與評價，請點擊下方按鈕開啟 Google 地圖直接查詢與撥號。", "size": "xs", "color": "#555555", "wrap": True}],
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

    return FlexMessage(alt_text="🏥 已為您找到附近動物醫院與緊急聯絡方式", contents=FlexContainer.from_dict({"type": "carousel", "contents": bubbles[:10]}))


def build_followup_reminder_card(cat: dict, days_left: int) -> FlexMessage:
    cat_name = cat.get("name") or "毛孩"
    f_date_str = str(cat.get("next_followup_date") or "未設定")[:10]
    vet_name = (cat.get("vet_name") or "").strip() or "合作動物醫院"
    vet_phone = (cat.get("vet_phone") or "").strip()
    tel_uri = sanitize_tel_uri(vet_phone)
    vet_url = build_tokenized_dashboard_url(cat["id"], "vet", cat.get("owner_line_id") or "", hours=48)
    gcal_url = build_google_calendar_url(cat)

    badge = "今天就是回診日！" if days_left <= 0 else f"距離建議回診還有 {days_left} 天"
    header_color = "#D84315" if days_left <= 0 else "#1565C0"
    plan_preview = (cat.get("vet_care_plan") or "請攜帶居家飲食與血檢趨勢摘要與醫師確認").strip()[:160]

    footer_buttons = []
    if vet_url:
        footer_buttons.append({"type": "button", "style": "primary", "color": "#2E7D32", "height": "sm", "action": {"type": "uri", "label": "🏥 開啟 30 秒 SOAP（給醫師看）", "uri": vet_url}})
    if tel_uri:
        footer_buttons.append({"type": "button", "style": "primary", "color": "#C62828", "height": "sm", "action": {"type": "uri", "label": f"📞 致電 {vet_name} 確認預約"[:40], "uri": tel_uri}})
    if gcal_url:
        footer_buttons.append({"type": "button", "style": "secondary", "height": "sm", "action": {"type": "uri", "label": "📅 加入 Google 行事曆", "uri": gcal_url}})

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
        bubble["footer"] = {"type": "box", "layout": "vertical", "spacing": "sm", "paddingAll": "12px", "contents": footer_buttons}

    return FlexMessage(alt_text=f"🔔 {cat_name} 回診提醒：{badge}", contents=FlexContainer.from_dict(bubble))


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


# ==============================================================================
# 上下文解析、群組防吵與主人異常推播
# ==============================================================================
def should_respond_in_group(text: str) -> bool:
    t = text.strip()
    if not t:
        return False
    low = t.lower()
    if t in GROUP_EXACT_COMMANDS:
        return True
    if any(t.startswith(p) for p in ("綁定群組", "@RenalCare", "@renalcare", "小幫手", "機器人", "保母：", "保母:")):
        return True
    if GROUP_UNIT_PATTERN.search(t):
        return True
    if any(k in low for k in GROUP_TRIGGER_KEYWORDS):
        return True
    return False


def resolve_context(line_bot_api: MessagingApi, event) -> tuple[str | None, str | None, str, str, dict | None]:
    """統一解析 (user_id, group_id, role, display_name, active_cat)"""
    user_id = getattr(event.source, "user_id", None)
    group_id = getattr(event.source, "group_id", None)

    # 一對一聊天才顯示輸入動畫（LINE 規格限制群組不支援）
    if user_id and not group_id:
        try:
            line_bot_api.show_loading_animation(ShowLoadingAnimationRequest(chat_id=user_id, loading_seconds=30))
        except Exception:
            pass

    display_name = ""
    if user_id:
        try:
            if group_id:
                display_name = line_bot_api.get_group_member_profile(group_id, user_id).display_name
            else:
                display_name = line_bot_api.get_profile(user_id).display_name
        except Exception:
            pass

    if group_id:
        cat = get_group_bound_cat(group_id)
        if not cat:
            return user_id, group_id, "owner", display_name or "群組成員", None
        role = "owner" if (user_id and user_id == cat.get("owner_line_id")) else "sitter"
        return user_id, group_id, role, display_name or ("飼主" if role == "owner" else "群組協同成員"), cat

    cat, role = get_user_active_cat(user_id)
    default_name = {"owner": "飼主", "family": "家人", "sitter": "代顧保母"}.get(role, "飼主")
    return user_id, None, role, display_name or default_name, cat


def notify_owner_on_anomaly(
    line_bot_api: MessagingApi,
    cat: dict,
    recorder_role: str,
    recorder_name: str,
    result: dict,
    source_label: str,
    raw_preview: str = "",
) -> None:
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
        f"👤 回報者：{recorder_name}（代顧保母／協同成員）",
        f"📌 來源：{source_label}",
        f"⚠️ 異常重點：{alert_summary}",
    ]
    if raw_preview:
        lines.append(f"💬 原始回報：{raw_preview[:100]}")
    lines.append("建議立即查看儀表板、聯繫保母或直接致電主治動物醫院。")

    push_messages = [TextMessage(text="\n".join(lines))]
    action_card = build_action_footer_card(cat, owner_line_id, "owner", is_urgent=True)
    if action_card:
        push_messages.append(action_card)

    try:
        line_bot_api.push_message_with_http_info(PushMessageRequest(to=owner_line_id, messages=push_messages))
    except Exception as e:
        print(f"[Owner Push Notify Error] {e}")


def reply_with_quick_reply(
    line_bot_api: MessagingApi,
    reply_token: str,
    messages: list,
    quick_reply: QuickReply | None = None,
    in_group: bool = False,
) -> None:
    if messages and not in_group:
        messages[-1].quick_reply = quick_reply or build_default_quick_reply()
    line_bot_api.reply_message_with_http_info(ReplyMessageRequest(reply_token=reply_token, messages=messages))


# ==============================================================================
# FastAPI 路由
# ==============================================================================
@app.api_route("/", methods=["GET", "HEAD"])
def health_check():
    return {"status": "ok", "service": "RenalCare AI LINE Bot (Multi-Tenant)"}


@app.get("/cron/check-followups")
def cron_check_followups(key: str = Query(default=""), force: bool = Query(default=False)):
    """免費定時回診排程端點（供 cron-job.org 每日呼叫；回診前 3 天與當天自動推播）"""
    if CRON_SECRET and key != CRON_SECRET:
        raise HTTPException(status_code=403, detail="Forbidden")

    today_tw = datetime.now(TW_TZ).date()
    cats = supabase.table("cats").select("*").order("id", desc=False).execute().data or []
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
                    line_bot_api.push_message_with_http_info(PushMessageRequest(to=owner_id, messages=[card]))
                    sent.append({"cat": cat.get("name"), "followup_date": f_date.isoformat(), "days_left": days_left})
                except Exception as e:
                    print(f"[Followup Push Error] {e}")

    return {"status": "ok", "checked_date": today_tw.isoformat(), "notified_count": len(sent), "notified": sent}


@app.post("/callback")
async def callback(request: Request, x_line_signature: str = Header(None)):
    body = await request.body()
    try:
        handler.handle(body.decode("utf-8"), x_line_signature)
    except InvalidSignatureError:
        raise HTTPException(status_code=400, detail="Invalid signature")
    return "OK"


# ==============================================================================
# 事件 1：加入好友（個人獨立空間引導）
# ==============================================================================
@handler.add(FollowEvent)
def handle_follow(event: FollowEvent):
    user_id = getattr(event.source, "user_id", None)
    with ApiClient(configuration) as api_client:
        line_bot_api = MessagingApi(api_client)
        cat, _ = get_user_active_cat(user_id)
        if cat:
            msg = TextMessage(
                text=f"🐾 歡迎回來 RenalCare AI！您目前預設的照護對象為「{cat['name']}」（{cat.get('ckd_stage', 'CKD')}），可直接打字紀錄、拍照辨識或點下方選單操作。"
            )
            reply_with_quick_reply(line_bot_api, event.reply_token, [msg])
        else:
            reply_with_quick_reply(
                line_bot_api,
                event.reply_token,
                [build_onboarding_card()],
                quick_reply=build_onboarding_quick_reply(),
            )


# ==============================================================================
# 事件 2：加入群組（家庭／保母協同模式引導）
# ==============================================================================
@handler.add(JoinEvent)
def handle_join_group(event: JoinEvent):
    with ApiClient(configuration) as api_client:
        line_bot_api = MessagingApi(api_client)
        msg = (
            "🐾 大家好！我是 RenalCare AI 高齡腎貓協同照護小幫手。\n\n"
            "📌 請毛孩主人在此群組輸入：\n"
            "「綁定群組 貓咪名字」\n"
            "（例如：綁定群組 咪醬(體驗版)）\n\n"
            "🔇 群組防吵模式已啟用：平常大家閒聊時我會安靜潛水，只有在偵測到【飲食／體重回報】【異常急症】【照護照片】或【功能指令】時才會出手協助並同步紀錄！"
        )
        reply_with_quick_reply(line_bot_api, event.reply_token, [TextMessage(text=msg)], in_group=True)


# ==============================================================================
# 事件 3：Postback（一鍵載入體驗貓、設主治醫院、產生邀請碼與醫院連結）
# ==============================================================================
@handler.add(PostbackEvent)
def handle_postback(event: PostbackEvent):
    data = (event.postback.data or "").strip()
    with ApiClient(configuration) as api_client:
        line_bot_api = MessagingApi(api_client)
        user_id, group_id, role, _, cat = resolve_context(line_bot_api, event)
        in_group = bool(group_id)

        # 1. 一鍵建立 14 天獨立評審沙盒貓
        if data == "create_sandbox":
            if not user_id:
                return
            sandbox_cat = seed_sandbox_cat_for_user(user_id)
            intro = (
                "🎉 已為您的帳號建立專屬隔離的 14 天臨床體驗沙盒「咪醬(體驗版)」！\n\n"
                "• 內含 3 次跨系統血檢（腎臟＋貧血 HCT＋發炎 fSAA＋血鉀）\n"
                "• 內含 14 天連貫飲食／體重日誌、保母交接紀錄與 3 天後回診排程\n"
                "• 您可以隨意測試拍照、保母紅旗模擬（輸入 `保母：吐了兩次白沫完全不吃`）或點下方開啟三視角安全儀表板！"
            )
            reply_with_quick_reply(
                line_bot_api,
                event.reply_token,
                [TextMessage(text=intro), build_three_role_dashboard_card(sandbox_cat, user_id, "owner")],
                in_group=in_group,
            )
            return

        # 2. 附近醫院一鍵設為主治動物醫院
        if data.startswith("set_vet|"):
            if not cat:
                reply_with_quick_reply(
                    line_bot_api,
                    event.reply_token,
                    [TextMessage(text="⚠️ 您尚未建立毛孩檔案，請先點擊「🎮 一鍵載入體驗貓」或輸入 `建檔 橘子 12歲 4.2kg` 後再綁定主治醫院喔！"), build_onboarding_card()],
                    quick_reply=build_onboarding_quick_reply(),
                    in_group=in_group,
                )
                return
            if role == "sitter":
                reply_with_quick_reply(line_bot_api, event.reply_token, [TextMessage(text="🔒 僅毛孩主人可修改主治動物醫院設定。")], in_group=in_group)
                return

            parts = data.split("|", 3)
            vet_name = parts[1].strip() if len(parts) > 1 else ""
            vet_phone = parts[2].strip() if len(parts) > 2 else ""
            vet_addr = parts[3].strip() if len(parts) > 3 else ""

            supabase.table("cats").update({
                "vet_name": vet_name,
                "vet_phone": vet_phone,
                "vet_address": vet_addr,
            }).eq("id", cat["id"]).execute()

            cat["vet_name"], cat["vet_phone"], cat["vet_address"] = vet_name, vet_phone, vet_addr
            note = f"✅ 已將「{vet_name}」設為 {cat['name']} 的主治動物醫院！"
            if not vet_phone:
                note += "\n💡 地圖圖資未收錄該院電話，可至儀表板補填電話即可開啟紅旗一鍵直撥。"
            reply_with_quick_reply(line_bot_api, event.reply_token, [TextMessage(text=note), build_contact_vet_card(cat)], in_group=in_group)
            return

        # 3. 產生 6 碼保母邀請碼
        if data.startswith("invite_sitter|") or data.startswith("invite_family|"):
            if not cat or role != "owner" or not user_id:
                reply_with_quick_reply(line_bot_api, event.reply_token, [TextMessage(text="🔒 僅毛孩主人可產生協同邀請碼。")], in_group=in_group)
                return
            invite_role = "family" if data.startswith("invite_family|") else "sitter"
            role_zh = "協同家人" if invite_role == "family" else "代顧保母"
            code = issue_invite_code(cat["id"], invite_role, user_id)
            msg = (
                f"🔑 已為「{cat['name']}」產生專屬【{role_zh}】授權邀請碼（24 小時內有效）：\n\n"
                f"👉 請對方加入本 LINE 帳號後，直接傳送：\n"
                f"加入 {code}\n\n"
                f"🔒 權限說明：保母僅能回報此毛孩的照護紀錄與查看低壓力 SOP，無法瀏覽您的私人情緒日記或其他毛孩資料；您隨時可在網頁儀表板一鍵撤銷權限。"
            )
            reply_with_quick_reply(line_bot_api, event.reply_token, [TextMessage(text=msg)], in_group=in_group)
            return

        # 4. 產生 24H 醫院專屬 SOAP 分享連結
        if data.startswith("share_vet|"):
            if not cat or role not in ("owner", "family") or not user_id:
                reply_with_quick_reply(line_bot_api, event.reply_token, [TextMessage(text="🔒 僅毛孩主人或家人可產生醫院交接連結。")], in_group=in_group)
                return
            vet_url = build_tokenized_dashboard_url(cat["id"], "vet", user_id, hours=24, prefer_liff=False)
            msg = (
                f"🏥 【{cat['name']} 24 小時醫院專屬交接連結】\n"
                f"可直接轉傳給動物醫院或於診間開啟：\n\n"
                f"{vet_url}\n\n"
                f"🔒 隱私防越權保護：此連結限時 24 小時、嚴格鎖定醫院 SOAP 視角並自動過濾您的私人情緒日誌。"
            )
            reply_with_quick_reply(line_bot_api, event.reply_token, [TextMessage(text=msg)], in_group=in_group)
            return


# ==============================================================================
# 事件 4：接收定位 → 免費搜尋附近動物醫院與一鍵撥號／設為主治
# ==============================================================================
@handler.add(MessageEvent, message=LocationMessageContent)
def handle_location_message(event: MessageEvent):
    lat = event.message.latitude
    lon = event.message.longitude
    with ApiClient(configuration) as api_client:
        line_bot_api = MessagingApi(api_client)
        _, group_id, _, _, cat = resolve_context(line_bot_api, event)
        clinics = search_nearby_vets_free(lat, lon, radius_m=5000, limit=4)
        carousel = build_nearby_vets_carousel(lat, lon, clinics, cat)
        intro = (
            f"📍 已搜尋方圓 5 公里內最近的動物醫院（找到 {len(clinics)} 家），左右滑動即可一鍵撥號、導航或「⭐ 設為主治動物醫院」："
            if clinics
            else "📍 已收到您的定位！請左右滑動卡片聯繫主治醫院，或透過 Google 地圖開啟附近 24H 急診醫院清單："
        )
        reply_with_quick_reply(
            line_bot_api,
            event.reply_token,
            [TextMessage(text=intro), carousel],
            quick_reply=build_default_quick_reply() if cat else build_onboarding_quick_reply(),
            in_group=bool(group_id),
        )


# ==============================================================================
# 事件 5：文字訊息（多租戶隔離、群組防吵、快速建檔、6 碼邀請加入）
# ==============================================================================
@handler.add(MessageEvent, message=TextMessageContent)
def handle_text_message(event: MessageEvent):
    user_text = event.message.text.strip()
    with ApiClient(configuration) as api_client:
        line_bot_api = MessagingApi(api_client)
        user_id, group_id, role, recorder_name, cat = resolve_context(line_bot_api, event)
        in_group = bool(group_id)

        # --- 群組專用指令：綁定／解除綁定群組 ---
        if in_group:
            if user_text.startswith("綁定群組"):
                target_name = user_text.replace("綁定群組", "", 1).strip()
                owned_cats = [c for c in get_accessible_cats(user_id) if c.get("_role") == "owner"]
                if not owned_cats:
                    reply_with_quick_reply(line_bot_api, event.reply_token, [TextMessage(text="⚠️ 請先私訊本官方帳號建立毛孩（或載入體驗貓），再回到群組輸入「綁定群組 貓咪名字」喔！")], in_group=True)
                    return
                matched = (
                    next((c for c in owned_cats if c["name"] == target_name), None)
                    or (next((c for c in owned_cats if target_name in c["name"]), None) if target_name else owned_cats[0])
                )
                if not matched:
                    names = "、".join(c["name"] for c in owned_cats)
                    reply_with_quick_reply(line_bot_api, event.reply_token, [TextMessage(text=f"找不到您名下的「{target_name}」，可綁定名單：{names}")], in_group=True)
                    return
                supabase.table("cats").update({"bound_group_id": ""}).eq("bound_group_id", group_id).execute()
                supabase.table("cats").update({"bound_group_id": group_id}).eq("id", matched["id"]).execute()
                reply_with_quick_reply(
                    line_bot_api,
                    event.reply_token,
                    [TextMessage(text=f"✅ 群組綁定成功！本群組已連動「{matched['name']}」（{matched.get('ckd_stage', 'CKD')}）。\n之後群組成員回報飲食、體重或傳血檢／牙齦照都會自動歸檔，遇急症將同步私訊推播給主人！")],
                    in_group=True,
                )
                return

            if user_text == "解除群組綁定" and cat:
                if role != "owner":
                    reply_with_quick_reply(line_bot_api, event.reply_token, [TextMessage(text="🔒 僅毛孩主人可解除群組綁定。")], in_group=True)
                    return
                supabase.table("cats").update({"bound_group_id": ""}).eq("id", cat["id"]).execute()
                reply_with_quick_reply(line_bot_api, event.reply_token, [TextMessage(text=f"✅ 已解除本群組與「{cat['name']}」的連動。")], in_group=True)
                return

            # 群組未綁定或純閒聊 → 靜默不打擾
            if not cat or not should_respond_in_group(user_text):
                return

        # --- 免先有毛孩也能使用的全域指令 ---
        # A. 載入體驗沙盒貓
        if user_text in ("載入體驗貓", "體驗模式", "體驗貓", "/sandbox"):
            if user_id:
                sandbox_cat = seed_sandbox_cat_for_user(user_id)
                reply_with_quick_reply(
                    line_bot_api,
                    event.reply_token,
                    [TextMessage(text="🎉 已載入您專屬的 14 天體驗貓「咪醬(體驗版)」！"), build_three_role_dashboard_card(sandbox_cat, user_id, "owner")],
                    in_group=in_group,
                )
            return

        # B. 透過 6 碼邀請碼加入協同照護（保母／家人）
        if user_text.startswith("加入 ") or user_text.startswith("/加入 "):
            code = re.sub(r"[^0-9]", "", user_text.split(" ", 1)[1])
            if len(code) != 6 or not user_id:
                reply_with_quick_reply(line_bot_api, event.reply_token, [TextMessage(text="⚠️ 請輸入正確的 6 碼邀請碼，例如：加入 839201")], in_group=in_group)
                return
            tok_rows = supabase.table("handoff_tokens").select("*").eq("token", f"INV-{code}").limit(1).execute().data or []
            if not tok_rows:
                reply_with_quick_reply(line_bot_api, event.reply_token, [TextMessage(text="❌ 找不到這組邀請碼，請向主人重新索取。")], in_group=in_group)
                return
            tok = tok_rows[0]
            exp = parse_iso_dt(tok.get("expires_at"))
            if exp and exp < datetime.now(timezone.utc):
                reply_with_quick_reply(line_bot_api, event.reply_token, [TextMessage(text="⏰ 這組邀請碼已超過 24 小時效期，請主人重新產生。")], in_group=in_group)
                return

            join_role = "family" if tok.get("target_role") == "invite_family" else "sitter"
            target_cat_id = tok["cat_id"]
            supabase.table("cat_members").upsert(
                {"cat_id": target_cat_id, "line_user_id": user_id, "role": join_role, "display_name": recorder_name},
                on_conflict="cat_id,line_user_id",
            ).execute()
            set_user_active_cat(user_id, target_cat_id)
            target_cat = supabase.table("cats").select("*").eq("id", target_cat_id).single().execute().data

            # 通知主人有新成員加入
            owner_id = target_cat.get("owner_line_id")
            if owner_id and owner_id != user_id:
                try:
                    line_bot_api.push_message_with_http_info(
                        PushMessageRequest(
                            to=owner_id,
                            messages=[TextMessage(text=f"🤝 通知：「{recorder_name}」已透過邀請碼加入「{target_cat['name']}」的協同照護名單（身分：{'家人' if join_role == 'family' else '保母'}）。")],
                        )
                    )
                except Exception:
                    pass

            reply_with_quick_reply(
                line_bot_api,
                event.reply_token,
                [
                    TextMessage(text=f"✅ 加入成功！您現在已是「{target_cat['name']}」的{'協同家人' if join_role == 'family' else '代顧保母'}。\n日常餵食直接打字或拍照回報即可，異常時系統會自動通知主人！"),
                    build_three_role_dashboard_card(target_cat, user_id, join_role),
                ],
                in_group=in_group,
            )
            return

        # C. LINE 內直接快速建檔（不需跳外部網頁）
        if user_text in ("建檔", "新增毛孩", "/建檔"):
            guide = (
                "🐾 【LINE 快速建立毛孩檔案】\n"
                "請直接輸入一行資訊，格式：\n"
                "👉 建檔 名字 年齡 體重\n\n"
                "範例：\n"
                "• 建檔 橘子 12歲 4.2kg\n"
                "• 建檔 麻糬 15 3.8\n\n"
                "建立完成後，系統會自動計算每日飲水目標並為您開通獨立隔離空間！"
            )
            reply_with_quick_reply(line_bot_api, event.reply_token, [TextMessage(text=guide)], in_group=in_group)
            return

        if user_text.startswith("建檔 ") or user_text.startswith("新增毛孩 "):
            if not user_id:
                return
            raw_args = user_text.split(" ", 1)[1].strip()
            tokens = raw_args.split()
            new_name = tokens[0][:20]
            age_match = re.search(r"(\d+)\s*歲", raw_args)
            w_match = re.search(r"(\d+(?:\.\d+)?)\s*(?:kg|公斤)", raw_args, re.IGNORECASE)

            nums = [t for t in tokens[1:] if re.fullmatch(r"\d+(?:\.\d+)?", t)]
            age_val = int(age_match.group(1)) if age_match else (int(float(nums[0])) if len(nums) >= 1 else 10)
            w_val = float(w_match.group(1)) if w_match else (float(nums[1]) if len(nums) >= 2 else 4.0)
            water_target = max(100, int(round(w_val * 50)))
            food_target = max(80, int(round(w_val * 35)))

            created = supabase.table("cats").insert({
                "name": new_name,
                "age_years": max(1, min(30, age_val)),
                "ckd_stage": "IRIS Stage 2",
                "baseline_weight_kg": round(w_val, 2),
                "target_food_g": food_target,
                "target_water_ml": water_target,
                "owner_line_id": user_id,
                "is_active": True,
            }).execute().data[0]
            set_user_active_cat(user_id, created["id"])

            reply_with_quick_reply(
                line_bot_api,
                event.reply_token,
                [
                    TextMessage(
                        text=f"🎉 已為您建立獨立毛孩檔案「{new_name}」（{created['age_years']} 歲／基準體重 {created['baseline_weight_kg']} kg）！\n"
                             f"系統已自動試算預設目標：食量 {food_target}g、飲水 {water_target}ml。\n"
                             f"接下來可直接打字回報、傳血檢照，或點下方開啟儀表板細調參數。"
                    ),
                    build_three_role_dashboard_card(created, user_id, "owner"),
                ],
                in_group=in_group,
            )
            return

        # D. 舊資料認領（僅認領 owner_line_id 為空值的歷史舊貓，絕不影響其他租戶）
        if user_text in ("綁定主人", "/綁定主人", "認領舊資料"):
            if user_id and not in_group:
                unclaimed = supabase.table("cats").select("id, name").is_("owner_line_id", "null").execute().data or []
                if unclaimed:
                    for uc in unclaimed:
                        supabase.table("cats").update({"owner_line_id": user_id}).eq("id", uc["id"]).execute()
                    set_user_active_cat(user_id, unclaimed[0]["id"])
                    names = "、".join(u["name"] for u in unclaimed)
                    msg = f"✅ 已將未綁定的既有檔案（{names}）歸入您的專屬隔離帳號！"
                else:
                    msg = "✅ 您已啟用多租戶隱私隔離模式！您名下的毛孩已自動綁定至本帳號；若要授權保母協同，請點「⚙️ 個人設定 → 產生 6 碼保母邀請碼」。"
                reply_with_quick_reply(line_bot_api, event.reply_token, [TextMessage(text=msg)])
            return

        # E. 拍照指南與連絡醫院（即使尚未建檔也能立即查附近醫院）
        if user_text in ("拍照指南", "怎麼拍", "使用說明", "/help", "help"):
            reply_with_quick_reply(
                line_bot_api,
                event.reply_token,
                [TextMessage(text=build_photo_guide_text())],
                quick_reply=build_default_quick_reply() if cat else build_onboarding_quick_reply(),
                in_group=in_group,
            )
            return

        if user_text in ("連絡醫院", "聯絡醫院", "附近醫院", "找醫院", "動物醫院", "附近動物醫院", "急診"):
            reply_with_quick_reply(
                line_bot_api,
                event.reply_token,
                [build_contact_vet_card(cat)],
                quick_reply=build_default_quick_reply() if cat else build_onboarding_quick_reply(),
                in_group=in_group,
            )
            return

        # --- 以下功能需要有歸屬毛孩；若為全新用戶則引導載入體驗沙盒或建檔 ---
        if not cat:
            reply_with_quick_reply(
                line_bot_api,
                event.reply_token,
                [build_onboarding_card()],
                quick_reply=build_onboarding_quick_reply(),
                in_group=in_group,
            )
            return

        cat_id = cat["id"]
        cat_name = cat.get("name", "毛孩")

        # 1. 查看醫囑與行事曆
        if user_text in ("查看醫囑", "最新醫囑", "醫囑", "/醫囑", "回診", "行事曆"):
            reply_with_quick_reply(line_bot_api, event.reply_token, [build_care_plan_card(cat, user_id or "", role)], in_group=in_group)
            return

        # 2. 即時健康快報
        if user_text in ("身體狀況", "貓咪狀況", "健康快報", "健康狀況", "確認身體狀況"):
            reply_with_quick_reply(line_bot_api, event.reply_token, [build_health_status_card(cat, user_id or "", role)], in_group=in_group)
            return

        # 3. 個人與協同設定
        if user_text in ("個人設定", "設定", "參數設定", "設定個人參數"):
            reply_with_quick_reply(line_bot_api, event.reply_token, [build_settings_card(cat, user_id or "", role)], in_group=in_group)
            return

        # 4. 邀請保母快捷文字指令
        if user_text in ("邀請保母", "產生邀請碼", "邀請家人"):
            if role != "owner" or not user_id:
                reply_with_quick_reply(line_bot_api, event.reply_token, [TextMessage(text="🔒 僅毛孩主人可產生協同邀請碼。")], in_group=in_group)
                return
            inv_role = "family" if "家人" in user_text else "sitter"
            code = issue_invite_code(cat_id, inv_role, user_id)
            reply_with_quick_reply(
                line_bot_api,
                event.reply_token,
                [TextMessage(text=f"🔑 已產生「{cat_name}」的 24 小時邀請碼：\n請對方加入本帳號後傳送「加入 {code}」即可完成授權！")],
                in_group=in_group,
            )
            return

        # 5. 三視角儀表板
        if user_text in ("儀表板", "三視角儀表板", "開啟儀表板", "/儀表板"):
            reply_with_quick_reply(line_bot_api, event.reply_token, [build_three_role_dashboard_card(cat, user_id or "", role)], in_group=in_group)
            return

        # 6. Demo 預覽：定時回診提醒卡片
        if user_text in ("測試回診提醒", "/測試回診提醒"):
            f_date = parse_iso_date(cat.get("next_followup_date"))
            days_left = (f_date - datetime.now(TW_TZ).date()).days if f_date else 3
            reply_with_quick_reply(line_bot_api, event.reply_token, [build_followup_reminder_card(cat, days_left)], in_group=in_group)
            return

        # 7. 我的毛孩列表（嚴格僅顯示此用戶可存取的毛孩）
        if user_text in ("/貓咪", "/毛孩", "毛孩列表", "貓咪列表"):
            my_cats = get_accessible_cats(user_id)
            lines = ["🐾 【您的專屬毛孩清單（多租戶隔離）】"]
            for c in my_cats:
                mark = "🟢（目前對象）" if c["id"] == cat_id else "⚪"
                r_tag = "" if c.get("_role") == "owner" else f"（{'家人' if c.get('_role') == 'family' else '保母'}）"
                lines.append(f"{mark} {c['name']}{r_tag}｜{c.get('ckd_stage', 'CKD')}")
            lines.append("\n💡 點選下方氣泡切換對象，或輸入「建檔 名字 年齡 體重」直接新增毛孩！")
            messages = [TextMessage(text="\n".join(lines))]
            footer = build_action_footer_card(cat, user_id or "", role, is_urgent=False)
            if footer:
                messages.append(footer)
            reply_with_quick_reply(line_bot_api, event.reply_token, messages, quick_reply=build_cat_switch_quick_reply(my_cats), in_group=in_group)
            return

        # 8. 切換毛孩（嚴格限制於自己有權存取的清單）
        if user_text.startswith("切換 ") or user_text.startswith("/切換 ") or user_text.startswith("切換毛孩 "):
            target_name = user_text.split(" ", 1)[1].strip()
            my_cats = get_accessible_cats(user_id)
            matched = next((c for c in my_cats if c["name"] == target_name), None) or next((c for c in my_cats if target_name in c["name"]), None)
            if matched and user_id:
                set_user_active_cat(user_id, matched["id"])
                m_role = matched.get("_role", "owner")
                messages = [TextMessage(text=f"✅ 已切換照護對象為「{matched['name']}」（{matched.get('ckd_stage', 'CKD')}）！")]
                footer = build_action_footer_card(matched, user_id, m_role, is_urgent=False)
                if footer:
                    messages.append(footer)
            else:
                names = "、".join(c["name"] for c in my_cats) if my_cats else "尚無毛孩"
                messages = [TextMessage(text=f"找不到您權限內的「{target_name}」喔！目前清單：{names}。")]
            reply_with_quick_reply(line_bot_api, event.reply_token, messages, in_group=in_group)
            return

        # 9. 保留「保母：」前綴方便單人於 Demo 台上模擬保母異常推播
        effective_role = role
        effective_name = recorder_name
        clean_text = user_text
        if clean_text.startswith("保母：") or clean_text.startswith("保母:"):
            effective_role = "sitter"
            effective_name = f"{recorder_name}(模擬保母)" if role == "owner" else recorder_name
            clean_text = clean_text[3:].strip()
        elif clean_text.lower().startswith("@renalcare"):
            clean_text = clean_text[10:].strip()

        # 10. 呼叫核心 AI 處理照護紀錄與自由問答
        is_urgent = False
        try:
            result = handle_owner_message(
                cat_id=cat_id,
                user_text=clean_text,
                recorder_name=effective_name,
                recorder_role="sitter" if effective_role == "sitter" else "owner",
            )
            reply_text = result["reply_text"]
            is_urgent = bool(result.get("guardrail", {}).get("is_red_flag") or result.get("should_notify_owner"))
            notify_owner_on_anomaly(
                line_bot_api=line_bot_api,
                cat=cat,
                recorder_role=effective_role,
                recorder_name=effective_name,
                result=result,
                source_label="群組照護回報" if in_group else "文字照護回報",
                raw_preview=clean_text,
            )
        except Exception as e:
            print(f"[Text Handler Error] {e}")
            reply_text = "🐾 收到您的訊息！目前 AI 雲端伺服器暫時尖峰忙碌，請稍候 10 秒再試一次。"

        messages = [TextMessage(text=reply_text)]
        footer = build_action_footer_card(cat, user_id or "", role, is_urgent=is_urgent)
        if footer:
            messages.append(footer)
        reply_with_quick_reply(line_bot_api, event.reply_token, messages, in_group=in_group)


# ==============================================================================
# 事件 6：多模態圖片自動分流（支援 1-on-1 與群組協同）
# ==============================================================================
@handler.add(MessageEvent, message=ImageMessageContent)
def handle_line_image(event: MessageEvent):
    with ApiClient(configuration) as api_client:
        line_bot_api = MessagingApi(api_client)
        line_bot_blob_api = MessagingApiBlob(api_client)
        user_id, group_id, role, recorder_name, cat = resolve_context(line_bot_api, event)
        in_group = bool(group_id)

        if not cat:
            if not in_group:
                reply_with_quick_reply(
                    line_bot_api,
                    event.reply_token,
                    [TextMessage(text="📷 收到照片了！在開始辨識建檔前，請先點擊下方建立您的專屬空間或載入體驗貓："), build_onboarding_card()],
                    quick_reply=build_onboarding_quick_reply(),
                )
            return

        is_urgent = False
        try:
            image_bytes = bytes(line_bot_blob_api.get_message_content(event.message.id))
            result = handle_image_message(
                cat_id=cat["id"],
                image_bytes=image_bytes,
                recorder_name=recorder_name,
                recorder_role="sitter" if role == "sitter" else "owner",
            )
            # 群組防吵：若只是家人傳的日常風景或美食照（other），安靜忽略不洗版
            if in_group and result.get("image_type") == "other":
                return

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
                recorder_role=role,
                recorder_name=recorder_name,
                result=result,
                source_label=img_label_map.get(result.get("image_type", "other"), "照片回報"),
            )
        except Exception as e:
            print(f"[Image Handler Error] {e}")
            reply_text = "📷 圖片收到囉！但目前 AI 影像辨識伺服器暫時忙碌，請確認照片清晰，稍候幾秒再重傳一次試試看。"

        messages = [TextMessage(text=reply_text)]
        footer = build_action_footer_card(cat, user_id or "", role, is_urgent=is_urgent)
        if footer:
            messages.append(footer)
        reply_with_quick_reply(line_bot_api, event.reply_token, messages, in_group=in_group)