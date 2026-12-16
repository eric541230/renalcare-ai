import json
import pandas as pd
import plotly.express as px
import streamlit as st
from core_ai import (
    supabase,
    check_red_flags,
    handle_owner_message,
    generate_vet_soap,
    generate_sitter_sop,
)

st.set_page_config(page_title="RenalCare AI | 高齡腎貓低壓力協同照護", page_icon="🐾", layout="wide")

CAT_ID = 1

# 讀取貓咪基本資料與日誌
cat = supabase.table("cats").select("*").eq("id", CAT_ID).single().execute().data
logs_res = (
    supabase.table("daily_logs")
    .select("*")
    .eq("cat_id", CAT_ID)
    .order("timestamp", desc=False)
    .execute()
    .data
)
labs_res = (
    supabase.table("medical_records")
    .select("*")
    .eq("cat_id", CAT_ID)
    .order("test_date", desc=True)
    .execute()
    .data
)
guardrail = check_red_flags(CAT_ID)

# === 側邊欄：角色切換（模擬不同權限視角）===
st.sidebar.title("🐾 RenalCare AI")
st.sidebar.markdown(f"**照護對象**：{cat['name']}（{cat['age_years']}歲 / {cat['ckd_stage']}）")
st.sidebar.markdown(f"**基準體重**：{cat['baseline_weight_kg']} kg")
st.sidebar.divider()

role = st.sidebar.radio(
    "切換檢視視角（分級權限 Demo）",
    ["🏠 飼主端（居家紀錄與趨勢）", "🏥 合作醫院端（免串接 SOAP）", "🤝 代顧保母端（低壓力 SOP）"],
)

# === 1. 飼主端視角 ===
if role.startswith("🏠"):
    st.title(f"🏠 {cat['name']} 的居家照護儀表板")

    if guardrail["is_red_flag"]:
        st.error(guardrail["mandatory_warning"])
    else:
        st.success("✅ 目前各項指標平穩，未觸發紅旗警訊。")
# 最新指標卡片（自動抓取最近一筆「非空值」的紀錄）
    df = pd.DataFrame(logs_res)
    latest_w = df["weight_kg"].dropna().iloc[-1] if not df["weight_kg"].dropna().empty else cat["baseline_weight_kg"]
    latest_f = df["food_g"].dropna().iloc[-1] if not df["food_g"].dropna().empty else 0
    latest_water = df["water_ml"].dropna().iloc[-1] if not df["water_ml"].dropna().empty else 0

    col1, col2, col3, col4 = st.columns(4)
    col1.metric("最新體重", f"{latest_w:.2f} kg", f"{latest_w - cat['baseline_weight_kg']:.2f} kg (對比基準)")
    col2.metric("最近攝食量", f"{latest_f:.0f} g", f"目標 {cat['target_food_g']:.0f} g")
    col3.metric("最近飲水量", f"{latest_water:.0f} ml", f"目標 {cat['target_water_ml']} ml")
    col4.metric("累積照護次數", f"{len(df)} 次", "持續追蹤中")

    st.divider()

    # 互動區塊：模擬 LINE 白話回報
    st.subheader("💬 快速白話回報（AI 自動提取數值 ＋ 情緒支持）")
    with st.form("owner_log_form"):
        user_msg = st.text_input("輸入今天狀況（例如：今天吃 110g 喝水 180ml，體重 4.02kg，覺得有點累）")
        submitted = st.form_submit_button("送出紀錄並分析")
        if submitted and user_msg.strip():
            with st.spinner("AI 正在提取數值並進行安全護欄檢查..."):
                try:
                    res = handle_owner_message(CAT_ID, user_msg)
                    st.info(res["reply_text"])
                    st.caption(f"已寫入雲端資料庫：{res['extracted']}")
                except Exception as e:
                    st.warning(f"目前 AI 伺服器暫時忙碌，請稍後再試。（{e}）")

    # 14 天趨勢圖
    st.subheader("📈 近 14 天體重與攝食趨勢")
    df["date"] = pd.to_datetime(df["timestamp"]).dt.strftime("%m/%d %H:%M")
    c1, c2 = st.columns(2)
    with c1:
        fig_w = px.line(df, x="date", y="weight_kg", markers=True, title="體重變化 (kg)")
        fig_w.add_hline(y=cat["baseline_weight_kg"] * 0.95, line_dash="dash", line_color="red", annotation_text="5% 紅旗警戒線")
        st.plotly_chart(fig_w, use_container_width=True)
    with c2:
        fig_f = px.bar(df, x="date", y="food_g", color="recorder_role", title="每日攝食量 (g) ＆ 協作紀錄者")
        fig_f.add_hline(y=cat["target_food_g"], line_dash="dot", line_color="green", annotation_text="每日目標")
        st.plotly_chart(fig_f, use_container_width=True)

# === 2. 合作醫院端視角（免串接 HIS 模式）===
elif role.startswith("🏥"):
    st.title("🏥 合作醫院端：30 秒免串接 SOAP 檢視頁")
    st.caption("🔒 隱私分級保護已啟用：本頁面已從底層過濾飼主私人情緒筆記（mood_note），僅呈現客觀臨床指標。")

    if guardrail["is_red_flag"]:
        st.error(guardrail["mandatory_warning"])

    col_a, col_b = st.columns([2, 1])
    with col_b:
        st.subheader("🩸 歷史血檢紀錄")
        st.dataframe(pd.DataFrame(labs_res)[["test_date", "bun", "crea", "sdma", "phosphorus"]], use_container_width=True)

    with col_a:
        st.subheader("📋 一頁式 SOAP 摘要（支援一鍵複製貼入 HIS）")
        if st.button("✨ 立即生成最新 SOAP 摘要", type="primary"):
            with st.spinner("正在整合 14 天居家數據與 2026 iCatCare 指南..."):
                try:
                    soap_data = generate_vet_soap(CAT_ID)
                    st.session_state["soap_data"] = soap_data
                except Exception as e:
                    st.warning(f"目前 AI 伺服器暫時忙碌（503），請等 10 秒再點一次。（{e}）")

        if "soap_data" in st.session_state:
            st.markdown(st.session_state["soap_data"]["soap_markdown"])
            st.divider()
            st.caption("👇 點擊右上角複製圖示，可直接貼入醫院現有 HIS 病歷系統：")
            st.code(st.session_state["soap_data"]["soap_markdown"], language="markdown")
            with st.expander("🔌 預留標準化 API JSON 介面預覽（Phase 2 HIS 串接用）"):
                st.json(st.session_state["soap_data"]["his_json"])

# === 3. 代顧保母端視角 ===
else:
    st.title(f"🤝 代顧保母端：{cat['name']} 低壓力照護交接頁")
    st.caption("免註冊即可檢視每日目標與緊急紅旗，並直接回報代顧狀況。")

    if st.button("📄 生成今日低壓力代顧 SOP 清單", type="primary"):
        with st.spinner("正在生成保母專屬 SOP..."):
            try:
                st.session_state["sitter_sop"] = generate_sitter_sop(CAT_ID)
            except Exception as e:
                st.warning(f"目前 AI 伺服器暫時忙碌，請稍後再試。（{e}）")

    if "sitter_sop" in st.session_state:
        st.markdown(st.session_state["sitter_sop"])

    st.divider()
    st.subheader("📝 保母快速回報（同步給飼主）")
    with st.form("sitter_form"):
        s_name = st.text_input("保母稱呼", value="保母小陳")
        s_msg = st.text_input("回報內容（例如：晚餐吃 70g 濕糧，有加溫水 40ml，精神穩定）")
        if st.form_submit_button("送出代顧回報") and s_msg.strip():
            with st.spinner("正在同步回報給飼主..."):
                try:
                    res = handle_owner_message(CAT_ID, s_msg, recorder_name=s_name, recorder_role="sitter")
                    st.success("已成功回報並同步至飼主儀表板！")
                    st.info(res["reply_text"])
                except Exception as e:
                    st.warning(f"目前 AI 伺服器暫時忙碌，請稍後再試。（{e}）")