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
        f"🔔 【RenalCare 異常推播警報】",
        f"🐾 對象：{cat_name}",
        f"👤 回報者：{recorder_name}（代顧保母）",
        f"📌 來源：{source_label}",
        f"⚠️ 異常重點：{alert_summary}",
    ]
    if raw_preview:
        lines.append(f"💬 原始回報：{raw_preview[:100]}")
    lines.append("建議立即查看儀表板或聯繫保母確認毛孩狀況。")

    push_messages = [TextMessage(text="\n".join(lines))]
    if DASHBOARD_URL.startswith("https://"):
        push_messages.append(build_dashboard_button(DASHBOARD_URL))

    try:
        line_bot_api.push_message_with_http_info(
            PushMessageRequest(to=owner_line_id, messages=push_messages)
        )
    except Exception as e:
        print(f"[Owner Push Notify Error] {e}")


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
                    f"之後其他 LINE 帳號傳來的回報會自動辨識為【代顧保母】，且發生異常時系統會即時推播通知您！"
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

        # 保留「保母：」前綴測試支援（即使尚未綁定或想手動模擬保母視角也可使用）
        if user_text.startswith("保母：") or user_text.startswith("保母:"):
            recorder_role = "sitter"
            recorder_name = f"{recorder_name}(模擬保母)" if user_id == cat.get("owner_line_id") else recorder_name
            user_text = user_text[3:].strip()

        try:
            result = handle_owner_message(
                cat_id=CAT_ID,
                user_text=user_text,
                recorder_name=recorder_name,
                recorder_role=recorder_role,
            )
            reply_text = result["reply_text"]
            # 若為保母回報且觸發異常，同步推播給主人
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
        recorder_role, recorder_name, cat = get_user_context(line_bot_api, user_id)

        try:
            image_bytes = bytes(line_bot_blob_api.get_message_content(event.message.id))
            result = handle_image_message(
                cat_id=CAT_ID,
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
        if DASHBOARD_URL.startswith("https://"):
            messages.append(build_dashboard_button(DASHBOARD_URL))

        line_bot_api.reply_message_with_http_info(
            ReplyMessageRequest(
                reply_token=event.reply_token,
                messages=messages,
            )
        )