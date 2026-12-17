import os
from dotenv import load_dotenv
from fastapi import FastAPI, Request, Header, HTTPException
from linebot.v3 import WebhookHandler
from linebot.v3.exceptions import InvalidSignatureError
from linebot.v3.messaging import (
    Configuration,
    ApiClient,
    MessagingApi,
    ReplyMessageRequest,
    TextMessage,
)
from linebot.v3.webhooks import MessageEvent, TextMessageContent
from core_ai import handle_owner_message

load_dotenv()

app = FastAPI(title="RenalCare AI LINE Bot")

LINE_CHANNEL_SECRET = os.getenv("0a16e165d2dfdeaa5200ce86a035f4b9", "")
LINE_CHANNEL_ACCESS_TOKEN = os.getenv("hNaIZGLQxL0PRlpEzb6HPDt00cB3srJZ0xrfKgCzjK6bD1DjIdzAgvgWj5j0G9wnZZJtkkyDGP678UaLpF4Jjz66I/oDuZFKasZEZ0xrOND3Ujiz6E0fNyeFy0MMM3NNUTO3AUOdP8r5pReymAAKUgdB04t89/1O/w1cDnyilFU=", "")

handler = WebhookHandler(LINE_CHANNEL_SECRET)
configuration = Configuration(access_token=LINE_CHANNEL_ACCESS_TOKEN)

CAT_ID = 1  # 預設對應 Supabase 中 id=1 的毛孩


@app.get("/")
def health_check():
    """供 Render 與 UptimeRobot 確認服務存活"""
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

    # 簡單指令：讓保母在訊息開頭打「保母：」就能自動標記角色
    recorder_name = "飼主"
    recorder_role = "owner"
    if user_text.startswith("保母：") or user_text.startswith("保母:"):
        recorder_name = "代顧保母"
        recorder_role = "sitter"
        user_text = user_text[3:].strip()

    try:
        result = handle_owner_message(
            cat_id=CAT_ID,
            user_text=user_text,
            recorder_name=recorder_name,
            recorder_role=recorder_role,
        )
        reply_text = result["reply_text"]
    except Exception:
        reply_text = "🐾 收到您的照護紀錄！目前 AI 雲端伺服器暫時尖峰忙碌，請稍候 10 秒再傳一次試試看。"

    with ApiClient(configuration) as api_client:
        line_bot_api = MessagingApi(api_client)
        line_bot_api.reply_message_with_http_info(
            ReplyMessageRequest(
                reply_token=event.reply_token,
                messages=[TextMessage(text=reply_text)],
            )
        )