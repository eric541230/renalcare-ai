import os
from dotenv import load_dotenv
from fastapi import FastAPI, Request, Header, HTTPException
from linebot.v3 import WebhookHandler
from linebot.v3.exceptions import InvalidSignatureError
from linebot.v3.messaging import (
    Configuration,
    ApiClient,
    MessagingApi,
    MessagingApiBlob,
    ReplyMessageRequest,
    PushMessageRequest,
    TextMessage,
    FlexMessage,
    FlexContainer,
    ShowLoadingAnimationRequest,
)
from linebot.v3.webhooks import MessageEvent, TextMessageContent, ImageMessageContent
from core_ai import handle_owner_message, handle_image_message, supabase

load_dotenv()

app = FastAPI(title="RenalCare AI LINE Bot")

LINE_CHANNEL_SECRET = os.getenv("LINE_CHANNEL_SECRET", "").strip()
LINE_CHANNEL_ACCESS_TOKEN = os.getenv("LINE_CHANNEL_ACCESS_TOKEN", "").strip()
DASHBOARD_URL = os.getenv("DASHBOARD_URL", "").strip()

handler = WebhookHandler(LINE_CHANNEL_SECRET)
configuration = Configuration(access_token=LINE_CHANNEL_ACCESS_TOKEN)


def get_cat_dashboard_url(cat_id: int) -> str:
    if not DASHBOARD_URL.startswith("https://"):
        return ""
    sep = "&" if "?" in DASHBOARD_URL else "?"
    return f"{DASHBOARD_URL}{sep}cat_id={cat_id}"


def build_dashboard_button(url: str, cat_name: str = "") -> FlexMessage:
    """建立跳轉至對應毛孩儀表板的單一按鈕卡片"""
    label = f"📊 開啟「{cat_name}」儀表板" if cat_name else "📊 開啟照護趨勢儀表板"
    bubble = {
        "type": "bubble",
        "size": "kilo",
        "body": {
            "type": "box",
            "layout": "vertical",
            "paddingAll": "10px",
            "contents": [
                {
                    "type": "button",
                    "style": "primary",
                    "color": "#2E7D32",
                    "height": "sm",
                    "action": {
                        "type": "uri",
                        "label": label[:40],
                        "uri": url,
                    },
                }
            ],
        },
    }
    return FlexMessage(
        alt_text="開啟 RenalCare AI 照護儀表板",
        contents=FlexContainer.from_dict(bubble),
    )


def get_all_cats() -> list[dict]:
    res = supabase.table("cats").select("id, name, ckd_stage, owner_line_id, is_active").order("id", desc=False).execute()
    return res.data or []


def get_active_cat() -> dict:
    """取得目前啟用中的毛孩；若皆未標記則預設回傳第一隻"""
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
    """異常才推播：當保母回報觸發異常／紅旗時，主動推播通知已綁定的主人"""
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
    lines.append("建議立即查看儀表板或聯繫保母確認毛孩狀況。")

    push_messages = [TextMessage(text="\n".join(lines))]
    cat_url = get_cat_dashboard_url(cat["id"])
    if cat_url:
        push_messages.append(build_dashboard_button(cat_url, cat_name))

    try:
        line_bot_api.push_message_with_http_info(
            PushMessageRequest(to=owner_line_id, messages=push_messages)
        )
    except Exception as e:
        print(f"[Owner Push Notify Error] {e}")


def get_user_context(line_bot_api: MessagingApi, user_id: str | None) -> tuple[str, str, dict]:
    """觸發輸入中動畫，並查詢發訊者暱稱與目前啟用的毛孩檔案"""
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


@app.api_route("/", methods=["GET", "HEAD"])
def health_check():
    """供 Render 與外部監控（如 UptimeRobot）喚醒與檢查存活"""
    return {"status": "ok", "service": "RenalCare AI LINE Bot"}


@app.post("/callback")
async def callback(request: Request, x_line_signature: str = Header(None)):
    body = await request.body()
    body_str = body.decode("utf-8")
    try:
        handler.handle(body_str, x_line_signature)
    except InvalidSignatureError:
        raise HTTPException(status_code=400, detail="Invalid signature")
    return "OK"


@handler.add(MessageEvent, message=TextMessageContent)
def handle_text_message(event: MessageEvent):
    user_text = event.message.text.strip()
    user_id = getattr(event.source, "user_id", None)

    with ApiClient(configuration) as api_client:
        line_bot_api = MessagingApi(api_client)
        recorder_role, recorder_name, cat = get_user_context(line_bot_api, user_id)
        cat_id = cat["id"]
        cat_name = cat.get("name", "毛孩")

        # 1. 處理「綁定主人」指令（同步套用到所有已建檔毛孩）
        if user_text in ("/綁定主人", "綁定主人"):
            if user_id:
                supabase.table("cats").update({"owner_line_id": user_id}).neq("id", 0).execute()
                reply_text = (
                    f"✅ 綁定成功！已將您的帳號（{recorder_name}）設為所有毛孩的主人（目前紀錄對象：{cat_name}）。\n"
                    f"其他帳號傳來的回報將自動辨識為【代顧保母】，發生異常時會即時推播通知您！"
                )
            else:
                reply_text = "⚠️ 請在與機器人的「一對一聊天室」傳送「綁定主人」喔！"

            line_bot_api.reply_message_with_http_info(
                ReplyMessageRequest(reply_token=event.reply_token, messages=[TextMessage(text=reply_text)])
            )
            return

        # 2. 處理「毛孩列表」指令
        if user_text in ("/貓咪", "/毛孩", "毛孩列表", "貓咪列表"):
            cats = get_all_cats()
            lines = ["🐾 【已建檔毛孩清單】"]
            for c in cats:
                mark = "🟢（目前對象）" if c["id"] == cat_id else "⚪"
                lines.append(f"{mark} {c['name']}｜{c.get('ckd_stage', 'CKD')}")
            lines.append("\n💡 輸入「切換 貓咪名字」即可切換紀錄對象；若要新增毛孩，請點下方按鈕進入儀表板側邊欄建立！")
            messages = [TextMessage(text="\n".join(lines))]
            cat_url = get_cat_dashboard_url(cat_id)
            if cat_url:
                messages.append(build_dashboard_button(cat_url, cat_name))
            line_bot_api.reply_message_with_http_info(
                ReplyMessageRequest(reply_token=event.reply_token, messages=messages)
            )
            return

        # 3. 處理「切換 <貓名>」指令
        if user_text.startswith("切換 ") or user_text.startswith("/切換 ") or user_text.startswith("切換毛孩 "):
            target_name = user_text.split(" ", 1)[1].strip()
            cats = get_all_cats()
            matched = next((c for c in cats if c["name"] == target_name), None) or next(
                (c for c in cats if target_name in c["name"]), None
            )
            if matched:
                supabase.table("cats").update({"is_active": False}).neq("id", 0).execute()
                supabase.table("cats").update({"is_active": True}).eq("id", matched["id"]).execute()
                reply_text = f"✅ 已將目前紀錄對象切換為「{matched['name']}」（{matched.get('ckd_stage', 'CKD')}）！接下來傳送的文字與照片都會歸檔到牠的紀錄中。"
                messages = [TextMessage(text=reply_text)]
                new_url = get_cat_dashboard_url(matched["id"])
                if new_url:
                    messages.append(build_dashboard_button(new_url, matched["name"]))
            else:
                names = "、".join(c["name"] for c in cats) if cats else "尚無毛孩"
                messages = [TextMessage(text=f"找不到名為「{target_name}」的毛孩喔！目前清單：{names}。")]

            line_bot_api.reply_message_with_http_info(
                ReplyMessageRequest(reply_token=event.reply_token, messages=messages)
            )
            return

        # 4. 保留「保母：」前綴模擬測試支援
        if user_text.startswith("保母：") or user_text.startswith("保母:"):
            recorder_role = "sitter"
            recorder_name = f"{recorder_name}(模擬保母)" if user_id == cat.get("owner_line_id") else recorder_name
            user_text = user_text[3:].strip()

        # 5. 呼叫核心 AI 處理文字訊息
        try:
            result = handle_owner_message(
                cat_id=cat_id,
                user_text=user_text,
                recorder_name=recorder_name,
                recorder_role=recorder_role,
            )
            reply_text = result["reply_text"]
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
        cat_url = get_cat_dashboard_url(cat_id)
        if cat_url:
            messages.append(build_dashboard_button(cat_url, cat_name))

        line_bot_api.reply_message_with_http_info(
            ReplyMessageRequest(reply_token=event.reply_token, messages=messages)
        )


@handler.add(MessageEvent, message=ImageMessageContent)
def handle_line_image(event: MessageEvent):
    user_id = getattr(event.source, "user_id", None)

    with ApiClient(configuration) as api_client:
        line_bot_api = MessagingApi(api_client)
        line_bot_blob_api = MessagingApiBlob(api_client)
        recorder_role, recorder_name, cat = get_user_context(line_bot_api, user_id)
        cat_id = cat["id"]
        cat_name = cat.get("name", "毛孩")

        try:
            image_bytes = bytes(line_bot_blob_api.get_message_content(event.message.id))
            result = handle_image_message(
                cat_id=cat_id,
                image_bytes=image_bytes,
                recorder_name=recorder_name,
                recorder_role=recorder_role,
            )
            reply_text = result["reply_text"]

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
        cat_url = get_cat_dashboard_url(cat_id)
        if cat_url:
            messages.append(build_dashboard_button(cat_url, cat_name))

        line_bot_api.reply_message_with_http_info(
            ReplyMessageRequest(reply_token=event.reply_token, messages=messages)
        )