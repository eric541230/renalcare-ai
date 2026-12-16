import os
import json
from typing import Optional
from dotenv import load_dotenv
from google import genai
from google.genai import types
from pydantic import BaseModel
from supabase import create_client, Client

load_dotenv()

# 自動備援模型清單（遇到 503 塞車時自動切換下一個）
MODELS = ["gemini-3.5-flash-lite", "gemini-3.8-flash"]

# 初始化 Gemini 與 Supabase 客戶端
ai_client = genai.Client(api_key=os.getenv("GEMINI_API_KEY"))
supabase: Client = create_client(os.getenv("SUPABASE_URL"), os.getenv("SUPABASE_KEY"))

def call_gemini(contents, config=None):
    last_err = None
    for m in MODELS:
        try:
            return ai_client.models.generate_content(model=m, contents=contents, config=config)
        except Exception as e:
            last_err = e
            print(f"[備援提示] {m} 忙碌或不可用，自動切換下一個模型...")
    raise last_err

CLINICAL_GUIDELINES = """
【2026 iCatCare 貓慢性腎臟病(CKD)共識準則與 IRIS 標準摘要】
1. 低壓力照護 (Cat Friendly)：高齡腎貓對運輸與醫院環境極度敏感，應透過居家連續追蹤與獸醫遠距協同分流，減少非必要就醫緊迫。
2. IRIS 分級參考：Stage 2 (CREA 1.6-2.8 mg/dL, SDMA 18-25 ug/dL)，血磷控制目標應 < 4.6 mg/dL。
3. 營養與水分管理：維持穩定體重是關鍵；建議高含水腎臟處方濕糧或少量多餐溫熱食物，確保每日飲水達標（約 40-60 ml/kg）。
4. 紅旗警訊 (Red Flags)：體重較基準下降 >= 5%、連續 > 24 小時完全拒食、頻繁嘔吐、排尿困難/無尿、極度嗜睡或呼吸急促，必須立即聯繫獸醫評估。
5. 醫療界線：AI 僅提供照護趨勢整理與就醫分流參考，嚴禁進行醫療診斷、開立處方或建議調整藥物劑量。
"""

class LogExtraction(BaseModel):
    food_g: Optional[float] = None
    water_ml: Optional[float] = None
    weight_kg: Optional[float] = None
    is_anxious: bool = False
    summary_note: str = ""

class BloodTestExtraction(BaseModel):
    test_date: str
    bun: Optional[float] = None
    crea: Optional[float] = None
    sdma: Optional[float] = None
    phosphorus: Optional[float] = None


# === 1. 確定性安全護欄 ===
def check_red_flags(cat_id: int, raw_text: str = "", latest_weight: Optional[float] = None) -> dict:
    reasons = []
    urgent_keywords = ["吐血", "抽搐", "尿不出來", "一整天沒尿", "呼吸困難", "張口呼吸", "癱軟", "昏迷"]
    for kw in urgent_keywords:
        if kw in raw_text:
            reasons.append(f"偵測到急症關鍵字：「{kw}」")

    cat = supabase.table("cats").select("*").eq("id", cat_id).single().execute().data
    recent_logs = (
        supabase.table("daily_logs")
        .select("food_g, weight_kg")
        .eq("cat_id", cat_id)
        .order("timestamp", desc=True)
        .limit(10)
        .execute()
        .data
    )

    if cat:
        current_w = latest_weight if latest_weight else (recent_logs[0]["weight_kg"] if recent_logs else None)
        if current_w and cat.get("baseline_weight_kg"):
            drop_pct = (cat["baseline_weight_kg"] - current_w) / cat["baseline_weight_kg"] * 100
            if drop_pct >= 5.0:
                reasons.append(f"體重較基準 ({cat['baseline_weight_kg']}kg) 下降 {drop_pct:.1f}%（達 5% 紅旗門檻）")

        if len(recent_logs) >= 2 and cat.get("target_food_g"):
            if all((r.get("food_g") or 0) < cat["target_food_g"] * 0.5 for r in recent_logs):
                reasons.append("連續兩次紀錄攝食量低於目標 50%")

    return {
        "is_red_flag": len(reasons) > 0,
        "reasons": reasons,
        "mandatory_warning": (
            "⚠️ 【確定性安全護欄警示】系統偵測到高風險指標：" + "；".join(reasons) +
            "。為避免延誤病情，建議立即聯繫合作動物醫院進行專業分流評估（本系統僅供照護追蹤，不取代獸醫診斷）。"
        ) if reasons else ""
    }


# === 2. 處理飼主訊息：提取寫庫 + 缺口計算 + 情緒支持 ===
def handle_owner_message(cat_id: int, user_text: str, recorder_name: str = "飼主", recorder_role: str = "owner") -> dict:
    ext_res = call_gemini(
        contents=f"請從以下飼主對腎貓的照護訊息中提取數值（若無則填 null），並判斷飼主是否表現出焦慮、疲憊或自責情緒：\n訊息：{user_text}",
        config=types.GenerateContentConfig(
            response_mime_type="application/json",
            response_schema=LogExtraction,
            temperature=0.1,
        ),
    )
    extracted = LogExtraction.model_validate_json(ext_res.text)

    # 寫入 Supabase
    supabase.table("daily_logs").insert({
        "cat_id": cat_id,
        "recorder_name": recorder_name,
        "recorder_role": recorder_role,
        "food_g": extracted.food_g,
        "water_ml": extracted.water_ml,
        "weight_kg": extracted.weight_kg,
        "mood_note": user_text,
    }).execute()

    cat = supabase.table("cats").select("*").eq("id", cat_id).single().execute().data
    total_logs = supabase.table("daily_logs").select("id", count="exact").eq("cat_id", cat_id).execute().count
    guardrail = check_red_flags(cat_id, raw_text=user_text, latest_weight=extracted.weight_kg)

    gap_info = []
    if extracted.food_g is not None and cat.get("target_food_g"):
        gap_info.append(f"今日食量距離目標 ({cat['target_food_g']}g) 尚缺約 {max(0, cat['target_food_g'] - extracted.food_g):.0f}g")
    if extracted.water_ml is not None and cat.get("target_water_ml"):
        gap_info.append(f"今日水分距離目標 ({cat['target_water_ml']}ml) 尚缺約 {max(0, cat['target_water_ml'] - extracted.water_ml):.0f}ml")

    reply_prompt = f"""
你是「RenalCare AI」高齡腎貓低壓力協同照護助理。請用溫暖、簡潔的繁體中文回覆（150字內）：
- 參考準則：{CLINICAL_GUIDELINES}
- 貓咪：{cat['name']} ({cat['ckd_stage']})
- 紀錄者：{recorder_name} ({recorder_role})
- 飼主原話：{user_text}
- 系統已提取：食量={extracted.food_g}g, 飲水={extracted.water_ml}ml, 體重={extracted.weight_kg}kg
- 今日缺口：{"；".join(gap_info) if gap_info else "無數值缺口更新"}
- 飼主是否焦慮/自責：{extracted.is_anxious}（若為 True，先同理安撫，並肯定飼主已累積完成 {total_logs} 次細心照護紀錄）
- 嚴格遵守：不可開藥、不可診斷、照護建議須註明依據 2026 iCatCare 指南。
"""
    reply_res = call_gemini(contents=reply_prompt)
    final_reply = reply_res.text.strip()

    if guardrail["is_red_flag"]:
        final_reply = f"{guardrail['mandatory_warning']}\n\n{final_reply}"

    return {"extracted": extracted.model_dump(), "guardrail": guardrail, "reply_text": final_reply}


# === 3. 合作醫院端 SOAP 摘要（嚴格過濾 mood_note）===
def generate_vet_soap(cat_id: int) -> dict:
    cat = supabase.table("cats").select("*").eq("id", cat_id).single().execute().data
    logs = (
        supabase.table("daily_logs")
        .select("timestamp, recorder_role, food_g, water_ml, weight_kg")
        .eq("cat_id", cat_id)
        .order("timestamp", desc=True)
        .limit(14)
        .execute()
        .data
    )
    labs = (
        supabase.table("medical_records")
        .select("test_date, bun, crea, sdma, phosphorus")
        .eq("cat_id", cat_id)
        .order("test_date", desc=True)
        .limit(3)
        .execute()
        .data
    )

    guardrail = check_red_flags(cat_id)
    his_payload = {"cat_profile": cat, "red_flag_status": guardrail, "recent_14d_logs": logs, "blood_tests": labs}

    soap_prompt = f"""
請將以下標準化居家照護 JSON 數據，轉譯為獸醫師 30 秒可讀完的「繁體中文一頁式 SOAP 摘要」：
- S (Subjective)：客觀行為與飲食趨勢摘要（不包含飼主私人情緒）
- O (Objective)：體重變化百分比、近 14 天平均攝食/飲水、最新血檢數值對比
- A (Assessment 風險分流提示)：標註是否觸發紅旗，提供「居家觀察 vs. 建議回診」之資訊整理（禁止越界下診斷）
- P (Plan 照護協同建議)：依據 2026 iCatCare 指南列出待與獸醫確認的照護重點

數據：{json.dumps(his_payload, ensure_ascii=False)}
"""
    res = call_gemini(contents=soap_prompt)
    return {"his_json": his_payload, "soap_markdown": res.text.strip()}


# === 4. 代顧保母端 SOP 生成 ===
def generate_sitter_sop(cat_id: int) -> str:
    cat = supabase.table("cats").select("*").eq("id", cat_id).single().execute().data
    prompt = f"""
請為臨時協助照顧高齡腎貓「{cat['name']}」({cat['age_years']}歲, {cat['ckd_stage']}) 的到府保母，生成一份簡明易懂的【低壓力代顧 SOP 清單】（Markdown 格式）：
- 每日目標：食量 {cat['target_food_g']}g、水分 {cat['target_water_ml']}ml
- 包含：餵食與補水技巧、低壓力互動原則、以及必須立刻通知飼主的紅旗狀況。
"""
    return call_gemini(contents=prompt).text.strip()


if __name__ == "__main__":
    print("=== 測試 1：飼主焦慮訊息 ＋ 紅旗檢查 ===")
    out = handle_owner_message(1, "今天下班好累，咪醬只吃 55g 體重掉到 3.95kg，我覺得自己照顧得好差...")
    print(out["reply_text"])
    print("\n=== 測試 2：合作醫院端 SOAP 摘要 ===")
    print(generate_vet_soap(1)["soap_markdown"])