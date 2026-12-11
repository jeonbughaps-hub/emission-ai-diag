import os
import fitz
from google import genai
from google.genai import types
from PIL import Image
import io
import json
import re
import streamlit as st
from datetime import datetime
import gc
import warnings
import zipfile
import time

from langchain_text_splitters import RecursiveCharacterTextSplitter
from langchain_google_genai import GoogleGenerativeAIEmbeddings
from langchain_community.vectorstores import FAISS

warnings.filterwarnings("ignore", category=FutureWarning)

FAISS_DB_DIR = "faiss_vector_db"

def get_api_key():
    key = os.environ.get("GOOGLE_API_KEY")
    if not key:
        try:
            key = st.secrets.get("GOOGLE_API_KEY")
        except:
            return None
    return key

def build_vector_db(uploaded_kb_file):
    if not uploaded_kb_file: return False
    api_key = get_api_key()
    if not api_key:
        st.error("API 키를 찾을 수 없습니다.")
        return False

    kb_text = ""
    try:
        with zipfile.ZipFile(io.BytesIO(uploaded_kb_file.read())) as z:
            for inner_file in z.namelist():
                if "__MACOSX" in inner_file or inner_file.split("/")[-1].startswith("."): continue
                if inner_file.lower().endswith(".pdf"):
                    doc = fitz.open(stream=z.read(inner_file), filetype="pdf")
                    for page in doc:
                        kb_text += page.get_text("text") + "\n"
                    doc.close()
    except Exception as e:
        st.error(f"지식베이스 추출 실패: {e}")
        return False

    if not kb_text.strip(): return False

    try:
        text_splitter = RecursiveCharacterTextSplitter(chunk_size=1000, chunk_overlap=200)
        chunks = text_splitter.split_text(kb_text)
        embeddings = GoogleGenerativeAIEmbeddings(model="models/gemini-embedding-001", google_api_key=api_key)
        vector_db = FAISS.from_texts(chunks, embeddings)
        vector_db.save_local(FAISS_DB_DIR)
        return True
    except Exception as e:
        st.error(f"벡터 DB 생성/저장 실패: {e}")
        return False

def load_vector_db():
    api_key = get_api_key()
    if not api_key: return None
    if os.path.exists(FAISS_DB_DIR):
        try:
            embeddings = GoogleGenerativeAIEmbeddings(model="models/gemini-embedding-001", google_api_key=api_key)
            return FAISS.load_local(FAISS_DB_DIR, embeddings, allow_dangerous_deserialization=True)
        except:
            return None
    return None

def extract_pdfs_from_source(uploaded_files):
    pdf_list = []
    if not uploaded_files: return pdf_list
    if not isinstance(uploaded_files, list): uploaded_files = [uploaded_files]

    for uf in uploaded_files:
        file_name = uf.name.lower()
        if file_name.endswith(".pdf"):
            pdf_list.append((uf.name, uf))
        elif file_name.endswith(".zip"):
            try:
                with zipfile.ZipFile(io.BytesIO(uf.read())) as z:
                    for inner_file in z.namelist():
                        if "__MACOSX" in inner_file or inner_file.split("/")[-1].startswith("."): continue
                        if inner_file.lower().endswith(".pdf"):
                            pdf_list.append((inner_file, io.BytesIO(z.read(inner_file))))
            except Exception as e:
                st.error(f"ZIP 압축 해제 중 오류: {e}")
    return pdf_list

def convert_and_mask_images(pdf_list):
    all_images = []
    my_bar = st.progress(0.1, text="PDF 문서 정밀 스캔 중...")
    for idx, (name, fbytes) in enumerate(pdf_list):
        try:
            fbytes.seek(0)
            doc = fitz.open(stream=fbytes.read(), filetype="pdf")
            for page in doc:
                pix = page.get_pixmap(matrix=fitz.Matrix(1.5, 1.5))
                img = Image.open(io.BytesIO(pix.tobytes("jpeg", 80)))
                if img.mode != 'RGB': img = img.convert('RGB')
                all_images.append(img)
                del pix
                gc.collect()
            doc.close()
        except Exception:
            continue
    my_bar.empty()
    return all_images

# 💡 날짜 정규화 (23.11.17 / 2025,10,22 -> 2023-11-17 / 2025-10-22)
def _normalize_date(date_str: str) -> str:
    s = str(date_str or "").strip()
    m = re.search(r"(\d{2,4})\s*[-.,/년]\s*(\d{1,2})\s*[-.,/월]\s*(\d{1,2})", s)
    if m:
        yr = m.group(1)
        if len(yr) == 2:
            yr = "20" + yr
        return f"{yr}-{int(m.group(2)):02d}-{int(m.group(3)):02d}"
    return s

# 💡 시설명 정규화 키 추출 ("인쇄공정 흡착에 의한 시설 (AC-01)" / "흡착에 의한 시설(AC-01)" -> "AC-01")
def _facility_key(facility: str) -> str:
    f = str(facility or "").strip().upper()
    code_match = re.search(r"\b([A-Z]{1,4}\s*-?\s*\d{1,4})\b", f)
    if code_match:
        return re.sub(r"\s+", "", code_match.group(1))
    num_match = re.search(r"(도장시설|흡착|연소|방지시설)[^\d]*(\d+)", f)
    if num_match:
        return f"{num_match.group(1)}-{num_match.group(2)}"
    return re.sub(r"\s+", "", f)

# 💡 방지시설 데이터 정제, 중복·교차 추출 제거 및 기준 초과 자동 검산
def _verify_and_clean_prevention(rows: list, ppm_limit: float, eff_limit: float, limit_text: str) -> list:
    candidates = []
    seen_date_val = {}

    for row in rows:
        if not isinstance(row, dict):
            continue
        date_norm = _normalize_date(row.get("date", ""))
        facility = str(row.get("facility", "")).strip()
        val_str = str(row.get("value", "")).strip()
        if not date_norm and not facility:
            continue

        # "전단: -, 후단: 14.2ppm" -> "후단: 14.2ppm"
        val_str = re.sub(r"전단\s*[:：]?\s*(?:-|없음|N/A|미측정)\s*,?\s*", "", val_str, flags=re.IGNORECASE).strip()

        # 구분 간결화 ("2025년 상반기" -> "상반기")
        period = str(row.get("period", "반기")).strip()
        period = re.sub(r"\d{2,4}\s*년\s*", "", period).strip() or "반기"

        result = str(row.get("result", "적합")).strip()
        after_key = val_str
        if not any(k in val_str for k in ["미가동", "철거", "미측정", "휴지"]):
            after_match = re.search(r"후단\s*[:：]?\s*([0-9]+(?:\.[0-9]+)?)", val_str)
            if not after_match:
                after_match = re.search(r"([0-9]+(?:\.[0-9]+)?)\s*ppm", val_str, re.IGNORECASE)
            eff_match = re.search(r"효율\s*[:：]?\s*([0-9]+(?:\.[0-9]+)?)\s*%", val_str)

            if after_match:
                after_val = float(after_match.group(1))
                after_key = f"{after_val:.2f}"
                eff_val = float(eff_match.group(1)) if eff_match else None
                if after_val < ppm_limit:
                    result = "적합"
                elif eff_val is not None and eff_val >= eff_limit:
                    result = "적합"
                else:
                    result = "부적합"

        item = {
            "period": period,
            "date": date_norm,
            "facility": facility or "방지시설",
            "value": val_str,
            "limit": limit_text,
            "result": result,
            "_fac_key": _facility_key(facility),
            "_after_key": after_key
        }

        # 1차 중복 제거: 동일 날짜 + 동일 수치 (요약표 vs 상세 성적서)
        dv_key = (date_norm, after_key)
        if dv_key not in seen_date_val:
            seen_date_val[dv_key] = item
        else:
            prev_fac = seen_date_val[dv_key]["facility"]
            if len(facility) > len(prev_fac):
                seen_date_val[dv_key] = item

    candidates = list(seen_date_val.values())

    # 2차 중복 제거: 동일 날짜 + 동일 시설코드(예: AC-01)에 복수 수치가 붙은 교차 중복 제거
    final_list = []
    used_date_fac = set()
    used_year_fac_val = set()

    for item in candidates:
        yr = item["date"][:4] if len(item["date"]) >= 4 else ""
        df_key = (item["date"], item["_fac_key"])
        yfv_key = (yr, item["_fac_key"], item["_after_key"])

        if df_key in used_date_fac:
            continue
        if yr and yfv_key in used_year_fac_val:
            continue

        used_date_fac.add(df_key)
        if yr:
            used_year_fac_val.add(yfv_key)

        final_list.append({
            "period": item["period"],
            "date": item["date"],
            "facility": item["facility"],
            "value": item["value"],
            "limit": item["limit"],
            "result": item["result"]
        })

    final_list.sort(key=lambda x: (x["date"], x["facility"]))
    return final_list

# 💡 LDAR 연도별 병합 및 중복 제거
def _merge_ldar(rows: list) -> list:
    by_year = {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        year_m = re.search(r"(20\d{2})", str(row.get("year", "")))
        if not year_m:
            continue
        yr = year_m.group(1)
        if yr not in by_year:
            by_year[yr] = {
                "year": yr,
                "target_count": str(row.get("target_count", "-")).strip(),
                "leak_count": str(row.get("leak_count", "0")).strip(),
                "leak_rate": str(row.get("leak_rate", "-")).strip(),
                "recheck_done": str(row.get("recheck_done", "누출 없음")).strip(),
                "result": str(row.get("result", "적합")).strip()
            }
        else:
            prev_t = re.sub(r"[^0-9]", "", by_year[yr]["target_count"])
            curr_t = re.sub(r"[^0-9]", "", str(row.get("target_count", "")))
            if curr_t and (not prev_t or int(curr_t) > int(prev_t)):
                by_year[yr]["target_count"] = curr_t
            prev_l = re.sub(r"[^0-9]", "", by_year[yr]["leak_count"])
            curr_l = re.sub(r"[^0-9]", "", str(row.get("leak_count", "")))
            if curr_l and (not prev_l or int(curr_l) > int(prev_l)):
                by_year[yr]["leak_count"] = curr_l
                by_year[yr]["recheck_done"] = str(row.get("recheck_done", by_year[yr]["recheck_done"])).strip()
                by_year[yr]["result"] = str(row.get("result", by_year[yr]["result"])).strip()

    return [by_year[k] for k in sorted(by_year.keys())]

# 💡 냉각탑/열교환기 중복 제거 및 날짜순 정렬
def _clean_cooling(rows: list) -> list:
    cleaned = []
    seen = set()
    for row in rows:
        if not isinstance(row, dict):
            continue
        date_norm = _normalize_date(row.get("date", ""))
        facility = str(row.get("facility", "")).strip()
        val_str = str(row.get("value", "")).strip()
        key = (date_norm, facility, val_str)
        if key in seen or (not date_norm and not facility):
            continue
        seen.add(key)
        cleaned.append({
            "date": date_norm,
            "facility": facility,
            "value": val_str,
            "limit": str(row.get("limit", "50ppm 미만")).strip(),
            "result": str(row.get("result", "적합")).strip()
        })
    cleaned.sort(key=lambda x: (x["date"], x["facility"]))
    return cleaned

def analyze_log_compliance(measure_images, user_industry: str, vector_db):
    api_key = get_api_key()
    if not api_key:
        st.error("API 키를 찾을 수 없습니다. Secrets 설정을 확인하세요.")
        return {"parsed": {}, "raw": "API 키 오류"}

    client = genai.Client(api_key=api_key)

    industry_str = str(user_industry).upper()
    if any(x in industry_str for x in ["3", "III", "Ⅲ", "4", "IV", "Ⅳ"]):
        limit_text = "100ppm 미만 또는 저감효율 80% 이상"
        ppm_limit = 100.0
        eff_limit = 80.0
    else:
        limit_text = "50ppm 미만 또는 저감효율 90% 이상"
        ppm_limit = 50.0
        eff_limit = 90.0

    current_time = datetime.now().strftime("%Y-%m-%d %H:%M")

    retrieved_knowledge = ""
    if vector_db is not None:
        try:
            search_query = f"비산배출시설 {user_industry} 방지시설 냉각탑 열교환기 관리기준 및 행정처분"
            docs = vector_db.similarity_search(search_query, k=4)
            retrieved_knowledge = "\n".join([doc.page_content for doc in docs])
        except:
            retrieved_knowledge = ""

    extract_schema = {
        "type": "object",
        "properties": {
            "prevention": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "period": {"type": "string"},
                        "date": {"type": "string"},
                        "facility": {"type": "string"},
                        "value": {"type": "string"},
                        "result": {"type": "string"}
                    }
                }
            },
            "ldar": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "year": {"type": "string"},
                        "target_count": {"type": "string"},
                        "leak_count": {"type": "string"},
                        "leak_rate": {"type": "string"},
                        "recheck_done": {"type": "string"},
                        "result": {"type": "string"}
                    }
                }
            },
            "cooling": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "date": {"type": "string"},
                        "facility": {"type": "string"},
                        "value": {"type": "string"},
                        "limit": {"type": "string"},
                        "result": {"type": "string"}
                    }
                }
            }
        }
    }

    summary_schema = {
        "type": "object",
        "properties": {
            "scores": {
                "type": "object",
                "properties": {
                    "manager_score": {"type": "object", "properties": {"score": {"type": "integer"}, "grade": {"type": "string"}}},
                    "prevention_score": {"type": "object", "properties": {"score": {"type": "integer"}, "grade": {"type": "string"}}},
                    "ldar_score": {"type": "object", "properties": {"score": {"type": "integer"}, "grade": {"type": "string"}}},
                    "record_score": {"type": "object", "properties": {"score": {"type": "integer"}, "grade": {"type": "string"}}},
                    "overall_score": {"type": "object", "properties": {"score": {"type": "integer"}, "grade": {"type": "string"}}}
                }
            },
            "risk_matrix": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "item": {"type": "string"},
                        "probability": {"type": "string"},
                        "impact": {"type": "string"},
                        "priority": {"type": "string"}
                    }
                }
            },
            "improvement_roadmap": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "phase": {"type": "string"},
                        "action": {"type": "string"},
                        "expected_effect": {"type": "string"}
                    }
                }
            },
            "overall_opinion": {"type": "string"}
        }
    }

    extract_prompt = f"""당신은 환경부 비산배출시설 기술진단 전문 AI입니다. (시점: {current_time})
대상 업종: {user_industry} | 적용 배출기준: {limit_text}

[★ 최우선 지시사항 : 첨부된 페이지에서 연도 누락·중복 없이 정확히 추출 ★]
1. 방지시설 배출농도 (prevention):
   - 상세 '대기 측정기록부'나 '운영기록부', '연간 점검보고서(별지 제20호의6서식)'의 ② 요약표에서 측정일과 농도를 추출하세요. (THC 측정기기 정도검사 결과 및 15초 간격 로깅 데이터 개별 행은 제외)
   - 🚨 중복 및 교차 매칭 엄격 금지:
     > 한 표에 상반기(예: 5월)와 하반기(예: 12월) 측정일과 결과가 함께 적혀 있을 때, 각 날짜에 해당하는 실제 수치 1개만 정확히 연결하세요. 상반기 수치를 하반기 날짜에 중복 기입하거나 반대로 뒤섞지 마세요.
     > 동일한 날짜에 동일한 시설(예: AC-01)은 반드시 1건만 추출하세요.
   - 구분(period): "상반기", "하반기", "반기", "정기" 등 3글자 이내로 간결하게 적으세요.
   - 측정일(date): 반드시 "YYYY-MM-DD" 형식으로 적으세요. (예: 23.11.17 -> 2023-11-17)
   - 결과(value):
     > 전단과 후단이 모두 측정된 경우: "전단: OOppm, 후단: OOppm (효율 OO%)"
     > 후단만 측정된 경우: "후단: OOppm" (※ "전단: -," 같은 불필요한 문구 금지)
   - 판정(result): 후단 {int(ppm_limit)}ppm 미만 또는 저감효율 {int(eff_limit)}% 이상이면 "적합", 그 외 기준 초과 시 반드시 "부적합".

2. LDAR 누출 점검 (ldar):
   - 첨부된 페이지에 실제 LDAR 점검 기록이 있는 연도만 추출하세요. (기록이 없으면 빈 배열 `[]`)
   - 동일 연도에 여러 공정이 있으면 대상 개소와 누출 수를 합산하여 연도별 1개 객체만 생성하세요.
   - 누출 0건 또는 누출발생 시점 30일 이내 재조치 완료 시 "적합".

3. 냉각탑 및 열교환기 (cooling):
   - 실제 점검 기록이 있는 경우에만 추출하고, 없으면 빈 배열 `[]`.
"""

    all_prev, all_ldar, all_cooling = [], [], []
    chunk_size = 6

    try:
        total_pages = len(measure_images)
        for start_idx in range(0, total_pages, chunk_size):
            chunk_imgs = measure_images[start_idx:start_idx + chunk_size]
            res = client.models.generate_content(
                model='gemini-2.5-flash',
                contents=[extract_prompt] + chunk_imgs,
                config=types.GenerateContentConfig(
                    temperature=0.0,
                    response_mime_type="application/json",
                    response_schema=extract_schema
                )
            )
            chunk_data = json.loads(res.text.strip())
            all_prev.extend(chunk_data.get("prevention", []))
            all_ldar.extend(chunk_data.get("ldar", []))
            all_cooling.extend(chunk_data.get("cooling", []))

        final_prev = _verify_and_clean_prevention(all_prev, ppm_limit, eff_limit, limit_text)
        final_ldar = _merge_ldar(all_ldar)
        final_cooling = _clean_cooling(all_cooling)

        merged_facts = json.dumps({
            "prevention": final_prev,
            "ldar": final_ldar,
            "cooling": final_cooling
        }, ensure_ascii=False)

        summary_prompt = f"""당신은 환경부 비산배출시설 기술진단 전문 AI입니다. (시점: {current_time})
대상 업종: {user_industry} | 적용 배출기준: {limit_text}

아래는 첨부 문서 전체에서 추출·검증된 100% 팩트 데이터입니다.
{merged_facts}

[지식베이스 참고]
{retrieved_knowledge if retrieved_knowledge else "기본 환경 지식 활용"}

위 팩트 데이터만을 바탕으로 종합 점수(scores), 위험도 평가(risk_matrix), 단계별 개선 로드맵(improvement_roadmap), 종합 의견(overall_opinion)을 작성하세요.
- 추출된 모든 연도의 추이를 빠짐없이 반영하세요.
- 부적합 건이 있다면 반드시 종합 의견과 위험도에 명확히 명시하세요.
- 문서에 없는 연도나 누출 이력을 절대 지어내지 마세요.
"""
        summary_res = client.models.generate_content(
            model='gemini-2.5-flash',
            contents=[summary_prompt],
            config=types.GenerateContentConfig(
                temperature=0.0,
                response_mime_type="application/json",
                response_schema=summary_schema
            )
        )
        summary_data = json.loads(summary_res.text.strip())

        parsed_data = {
            "scores": summary_data.get("scores", {}),
            "prevention": {"data": final_prev},
            "ldar": {"data": final_ldar},
            "cooling": {"data": final_cooling},
            "risk_matrix": summary_data.get("risk_matrix", []),
            "improvement_roadmap": summary_data.get("improvement_roadmap", []),
            "overall_opinion": summary_data.get("overall_opinion", "-")
        }
        return {"parsed": parsed_data, "raw": json.dumps(parsed_data, ensure_ascii=False)}

    except Exception as e:
        st.error(f"1단계 데이터 추출 중 오류 발생: {e}")
        return {"parsed": {}, "raw": f"에러 발생: {e}"}

def generate_advanced_air_advice(station_name: str, pm10_val: str, o3_val: str):
    time.sleep(2)
    api_key = get_api_key()
    if not api_key: return "대기질 API 키 설정 오류."

    client = genai.Client(api_key=api_key)
    prompt = f"""
당신은 국립환경과학원 수준의 대기환경 전문 연구원입니다.
관할 측정소({station_name})의 현재 실시간 대기질은 미세먼지(PM10): {pm10_val} ㎍/m³, 오존(O3): {o3_val} ppm 입니다.
이 사업장은 '유기용제(VOCs)'를 다량 취급하는 비산배출시설입니다.

아래 3가지 소제목을 사용하여 총 800자 분량의 전문적인 '환경 관리 지침'을 작성하세요.
【1. 지역 대기질 현황 및 광화학적 영향 분석】
【2. 현장 비산배출원 선제적 통제 가이드】
【3. 방지시설 및 LDAR 연계 집중 관리 방안】
"""
    try:
        response = client.models.generate_content(
            model='gemini-2.5-flash',
            contents=[prompt],
            config=types.GenerateContentConfig(temperature=0.4)
        )
        return response.text.strip()
    except Exception as e:
        st.error(f"2단계 전문가 제언 중 오류 발생: {e}")
        return "AI 모델 통신 오류로 전문가 제언 생성을 일시 생략합니다."
