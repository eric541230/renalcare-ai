import os
from supabase import create_client
from rag_engine import get_embedding

GUIDELINES = [
    # 1. IRIS 2026 CKD 指引
    {
        "source_name": "IRIS 2026 CKD 診療指引",
        "category": "ckd_staging",
        "title": "腎病分期血磷控制與長期追蹤原則",
        "content": "慢性腎病貓依肌酸酐 (CREA) 與 SDMA 分為 1 至 4 期。控磷是延緩腎功能惡化最關鍵的營養策略之一，各期有對應的血磷控制目標；所有分期判讀皆須在貓咪水分充足、脫水校正後的穩定狀態下由獸醫師確認。",
    },
    {
        "source_name": "IRIS 2026 CKD 診療指引",
        "category": "ckd_anemia",
        "title": "腎貓共病：非再生性貧血 (HCT) 與血鉀監測",
        "content": "高齡腎貓常因紅血球生成素不足與慢性發炎併發貧血，當血容比 (HCT) 低於 25% 或持續偏低於 25%-28% 時須請獸醫師評估介入；同時應留意低血鉀引起的肌肉無力、脖子低垂與食慾不振，切勿自行補充鉀劑或鐵劑。",
    },
    # 2. iCatCare (原 ISFM) 2026 貓慢性腎病共識準則
    {
        "source_name": "iCatCare 2026 貓慢性腎病共識準則",
        "category": "ckd_nutrition",
        "title": "腎處方糧彈性比例與預防食物厭惡",
        "content": "臨床證據顯示，即使貓咪無法 100% 食用腎臟處方糧，只要處方糧占每日攝取量達 50% 以上仍具顯著保護與存活效益。切忌在貓咪住院、噁心或生病極度不適時強行更換新處方糧，以免產生食物厭惡 (Food Aversion)；應在病情穩定返家後採 1 至 4 週漸進式轉糧。",
    },
    {
        "source_name": "iCatCare 2026 貓慢性腎病共識準則",
        "category": "ckd_hydration",
        "title": "溫柔補水與乾濕混餵優先原則",
        "content": "維持水分平衡對腎貓至關重要。應優先透過提高濕糧比例（乾濕混餵）、多處擺放寬口水碗、流動飲水機或無鹽肉湯風味引誘自然喝水，避免日常以針筒強迫灌水造成貓咪強烈緊迫與嗆咳風險。",
    },
    {
        "source_name": "iCatCare 2026 貓慢性腎病共識準則",
        "category": "ckd_appetite",
        "title": "腎貓突然食慾下降的常見可逆原因",
        "content": "腎貓挑食或拒食不一定只是單純不愛吃處方糧，常見背後原因包含尿毒引起之噁心嘔吐、脫水、貧血、低血鉀、口腔潰瘍或牙周口炎疼痛。若連續 24 小時攝食量顯著低迷或完全拒食，應儘速與主治獸醫聯繫，切勿硬餓逼迫吃處方糧。",
    },
    # 3. WSAVA 全球營養評估指引
    {
        "source_name": "WSAVA 全球營養評估指引",
        "category": "nutrition_bcs",
        "title": "體態評分 (BCS) 與高齡肌少評估 (MCS)",
        "content": "理想貓咪 9 分制 BCS 約為 4-5 分（輕觸可摸到肋骨但無厚重脂肪）。對高齡慢病貓而言，除了看體重與 BCS，更須注意肌肉流失評估 (MCS)，可輕觸脊椎兩側、頭頂與骨盆肌肉；長毛貓因毛髮遮蔽，單靠照片易誤判，務必搭配雙手觸診確認。",
    },
    {
        "source_name": "WSAVA 全球營養評估指引",
        "category": "nutrition_feeding",
        "title": "提升高齡慢病貓進食意願的低壓力技巧",
        "content": "可將濕糧微微隔水加熱至接近體溫（約 37-38°C）釋放香氣，使用淺口寬碗避免鬍鬚疲勞，並將食碗置於安靜、遠離貓砂盆的區域，採少量多餐方式供應，避免強迫塞食傷害人貓信任。",
    },
    # 4. 貓友善與高齡貓低壓力照護指引
    {
        "source_name": "iCatCare / FelineVMA 貓友善照護指引",
        "category": "cat_friendly",
        "title": "降低就醫緊迫與保母代顧低壓力原則",
        "content": "外出與陌生環境極易造成高齡貓血壓與壓力荷爾蒙飆升。日常可將外出籠常駐客廳並放置熟悉氣味毛巾；若僅需討論居家數值或領取處方糧，可先帶結構化居家摘要 (SOAP) 與醫師溝通，減少貓咪無效外出。保母代顧期間應維持原餵食節奏、減少強行抱起或追逐。",
    },
    # 5. FLUTD / FIC 貓下泌尿道疾病照護準則 (為跨病種擴展預留底座)
    {
        "source_name": "貓下泌尿道疾病 (FLUTD / FIC) 臨床照護準則",
        "category": "flutd_emergency",
        "title": "排尿阻塞致命紅旗與無尿急症處置",
        "content": "貓咪若出現反覆進出貓砂盆蹲坐卻尿不出、排尿哀嚎、頻繁舔舐生殖器、血尿，或超過 24 小時完全無尿，極可能為尿道阻塞急症，短時間內可能危及生命並引發急性腎損傷與高血鉀，必須立即送往 24 小時動物醫院急診，切勿等待觀察。",
    },
    {
        "source_name": "貓下泌尿道疾病 (FLUTD / FIC) 臨床照護準則",
        "category": "flutd_prevention",
        "title": "泌尿道保健核心：增加飲水與貓砂盆減壓環境 (MEMO)",
        "content": "預防貓下泌尿道結石、結晶與自發性膀胱炎 (FIC) 的兩大基石為「提高每日飲水量以稀釋尿液（建議乾濕混餵或高濕糧）」與「環境減壓」：貓砂盆數量建議為貓口數加一、保持每日清潔、提供垂直躲藏空間並維持穩定生活作息。",
    },
]


def main():
    supabase = create_client(os.environ["SUPABASE_URL"], os.environ["SUPABASE_KEY"])
    # 先清空舊資料避免重複寫入
    supabase.table("vet_guidelines").delete().neq("id", 0).execute()

    inserted = 0
    for item in GUIDELINES:
        embed_text = f"{item['title']}：{item['content']}"
        vec = get_embedding(embed_text, task_type="RETRIEVAL_DOCUMENT")
        supabase.table("vet_guidelines").insert({
            "source_name": item["source_name"],
            "category": item["category"],
            "title": item["title"],
            "content": item["content"],
            "embedding": vec,
        }).execute()
        inserted += 1
        print(f"Inserted [{inserted}/{len(GUIDELINES)}] {item['source_name']} - {item['title']}")

    print("Done! RAG knowledge base is ready.")


if __name__ == "__main__":
    main()