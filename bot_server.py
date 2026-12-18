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

CAT_ID = 1


def build_dashboard_button(url: str) -> FlexMessage:
    """建立跳轉至公開儀表板的單一按鈕卡片"""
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
                        "label": "📊 開啟照護趨勢儀表板",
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


def get_user_context(line_bot_api: MessagingApi, user_id: str | None) -> tuple[str, str, dict]:
    """觸發輸入中動畫，並查詢發訊者暱稱與貓咪檔案"""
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

    cat = (
        supabase.table("cats")
        .select("name, owner_line_id")
        .eq("id", CAT_ID)
        .single()
        .execute()
        .data
    )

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
        cat_name = cat.get("name", "毛孩")

        # 處理「綁定主人」指令
        if user_text in ("/綁定主人", "綁定主人"):
            if user_id:
                supabase.table("cats").update({"owner_line_id": user_id}).eq("id", CAT_ID).execute()
                reply_text = (
                    f"✅ 綁定成功！已將您的帳號（{recorder_name}）設為「{cat_name}」的主人。\n"
                    f"之後其他 LINE 帳號傳來的回報，系統都會自動辨識為【代顧保母】喔！"
                )
            else:
                reply_text = "⚠️ 請在與機器人的「一對一聊天室」傳送「綁定主人」喔！"

            line_bot_api.reply_message_with_http_info(
                ReplyMessageRequest(
                    reply_token=event.reply_token,
                    messages=[TextMessage(text=reply_text)],
                )
            )
            return

        # 若尚未綁定主人，保留「保母：」前綴相容寫法
        if not cat.get("owner_line_id") and (user_text.startswith("保母：") or user_text.startswith("保母:")):
            recorder_role = "sitter"
            recorder_name = "代顧保母"
            user_text = user_text[3:].strip()

        try:
            result = handle_owner_message(
                cat_id=CAT_ID,
                user_text=user_text,
                recorder_name=recorder_name,
                recorder_role=recorder_role,
            )
            reply_text = result["reply_text"]
        except Exception as e:
            print(f"[Text Handler Error] {e}")
            reply_text = "🐾 收到您的訊息！目前 AI 雲端伺服器暫時尖峰忙碌，請稍候 10 秒再試一次。"

        messages = [TextMessage(text=reply_text)]
        if DASHBOARD_URL.startswith("https://"):
            messages.append(build_dashboard_button(DASHBOARD_URL))

        line_bot_api.reply_message_with_http_info(
            ReplyMessageRequest(
                reply_token=event.reply_token,
                messages=messages,
            )
        )


@handler.add(MessageEvent, message=ImageMessageContent)
def handle_line_image(event: MessageEvent):
    user_id = getattr(event.source, "user_id", None)

    with ApiClient(configuration) as api_client:
        line_bot_api = MessagingApi(api_client)
        line_bot_blob_api = MessagingApiBlob(api_client)
        recorder_role, recorder_name, _ = get_user_context(line_bot_api, user_id)

        try:
            # 從 LINE 伺服器下載使用者上傳的圖片位元組
            image_bytes = bytes(line_bot_blob_api.get_message_content(event.message.id))
            result = handle_image_message(
                cat_id=CAT_ID,
                image_bytes=image_bytes,
                recorder_name=recorder_name,
                recorder_role=recorder_role,
            )
            reply_text = result["reply_text"]
        except Exception as e:
            print(f"[Image Handler Error] {e}")
            reply_text = "📷 圖片收到囉！但目前 AI 影像辨識伺服器暫時忙碌，請確認照片文字清晰，稍候幾秒再重傳一次試試看。"

        messages = [TextMessage(text=reply_text)]
        if DASHBOARD_URL.startswith("https://"):
            messages.append(build_dashboard_button(DASHBOARD_URL))

        line_bot_api.reply_message_with_http_info(
            ReplyMessageRequest(
                reply_token=event.reply_token,
                messages=messages,
            )
        )