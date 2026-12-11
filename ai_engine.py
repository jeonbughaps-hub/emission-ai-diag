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

def _normalize_date(date_str: str) -> str:
    s = str(date_str or "").strip()
    m = re.search(r"(\d{2,4})\s*[-.,/년]\s*(\d{1,2})\s*[-.,/월]\s*(\d{1,2})", s)
    if m:
        yr = m.group(1)
        if len(yr) == 2:
            yr = "20" + yr
        return f"{yr}-{int(m.group(2)):02d}-{int(m.group(3)):02d}"
    return s

def _facility_key(facility: str) -> str:
    f = str(facility or "").strip().upper()
    code_match = re.search(r"\b([A-Z]{1,4}\s*-?\s*\d{1,4})\b", f)
    if code_match:
        return re.sub(r"\s+", "", code_match.group(1))
    num_match = re.search(r"(도장시설|흡착|연소|방지시설)[^\d]*(\d+)", f)
    if num_match:
        return f"{num_match.group(1)}-{num_match.group(2)}"
    return re.sub(r"\s+", "", f)

def _postprocess_prevention(parsed_data: dict, ppm_limit: float, eff_limit: float, limit_text: str):
    prev = parsed_data.get("prevention", {})
    if not isinstance(prev, dict):
        return
    rows = prev.get("data", [])
    if not isinstance(rows, list):
        return

    cleaned = []
    seen_date_fac = set()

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

        # 동일 날짜 + 동일 시설코드 중복 제거
        fac_key = _facility_key(facility)
        df_key = (date_norm, fac_key)
        if df_key in seen_date_fac:
            continue
        seen_date_fac.add(df_key)

        result = str(row.get("result", "적합")).strip()
        if not any(k in val_str for k in ["미가동", "철거", "미측정", "휴지"]):
            after_match = re.search(r"후단\s*[:：]?\s*([0-9]+(?:\.[0-9]+)?)", val_str)
            if not after_match:
                after_match = re.search(r"([0-9]+(?:\.[0-9]+)?)\s*ppm", val_str, re.IGNORECASE)
            eff_match = re.search(r"효율\s*[:：]?\s*([0-9]+(?:\.[0-9]+)?)\s*%", val_str)

            if after_match:
                after_val = float(after_match.group(1))
                eff_val = float(eff_match.group(1)) if eff_match else None
                if after_val < ppm_limit:
                    result = "적합"
                elif eff_val is not None and eff_val >= eff_limit:
                    result = "적합"
                else:
                    result = "부적합"

        cleaned.append({
            "period": period,
            "date": date_norm,
            "facility": facility or "방지시설",
            "value": val_str,
            "limit": limit_text,
            "result": result
        })

    cleaned.sort(key=lambda x: (x["date"], x["facility"]))
    parsed_data["prevention"]["data"] = cleaned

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

    response_schema = {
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
            "prevention": {
                "type": "object",
                "properties": {
                    "data": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "period": {"type": "string"},
                                "date": {"type": "string"},
                                "facility": {"type": "string"},
                                "value": {"type": "string"},
                                "limit": {"type": "string"},
                                "result": {"type": "string"}
                            }
                        }
                    }
                }
            },
            "ldar": {
                "type": "object",
                "properties": {
                    "data": {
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
                    }
                }
            },
            "cooling": {
                "type": "object",
                "properties": {
                    "data": {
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

    prompt = f"""당신은 환경부 비산배출시설 기술진단 전문 AI입니다. (시점: {current_time})
대상 업종: {user_industry} | 적용 배출기준: {limit_text}

[★ 최우선 지시사항 : 전체 문서 전수조사 및 정확한 매칭 ★]
1. 첨부된 모든 문서/이미지를 처음부터 끝까지 빠짐없이 스캔하여 모든 연도의 데이터를 추출하세요. (연간 점검보고서 ② 요약표와 운영기록부, 대기 측정기록부 모두 확인하되, 동일 측정 건은 중복 추출하지 말고 1건만 추출)

2. 방지시설 농도 (prevention):
   - 🚨 상·하반기 슬래시(/) 표기 오인 엄격 금지 (매우 중요):
     > 표에 측정일이나 결과가 `2023.06.26 / 2023.12.26` 및 `1.9 / 4.4` (또는 `23.1 / 56.7`)처럼 슬래시(`/`)로 두 개가 병기된 경우, 이것은 **전단/후단이 아니라 상반기(1차) 후단 농도와 하반기(2차) 후단 농도**입니다.
     > 문서에 명시적으로 '전단', '후단' 또는 '처리효율(%)'이 적혀 있는 경우에만 전·후단으로 기록하세요. 슬래시(`/`)로 된 상·하반기 수치를 절대 `전단: 1.9ppm, 후단: 4.4ppm`으로 합쳐 적지 말고, 상반기 날짜에는 `후단: 1.9ppm`, 하반기 날짜에는 `후단: 4.4ppm`으로 각각 분리하여 1건씩 넣으세요.
   - 🚨 중복 추출 금지: 동일한 날짜에 동일한 시설(예: AC-01)은 반드시 1건만 추출하세요. 요약표와 운영기록부에 같은 측정값이 중복 등장하면 1건만 남기세요.
   - 🚨 구분(period): "상반기", "하반기", "반기", "정기" 등 3글자 이내로 간결하게 적으세요.
   - 🚨 측정일(date): 반드시 "YYYY-MM-DD" 형식으로 적으세요. (예: 23.11.17 -> 2023-11-17)
   - 🚨 결과(value) 양식:
     > 전단과 후단이 실제로 모두 측정된 경우: "전단: OOppm, 후단: OOppm (효율 OO%)"
     > 후단만 측정된 경우: "후단: OOppm" (※ "전단: -," 같은 불필요한 문구 금지)
   - 🚨 적합/부적합 엄격 판정:
     > 후단 {int(ppm_limit)}ppm 미만 또는 저감효율 {int(eff_limit)}% 이상이면 "적합", 그 외 기준 초과 시 반드시 "부적합".

3. LDAR 누출 점검 (ldar):
   - 문서에 실제로 기록된 연도만 추출하세요. (없는 연도 지어내기 금지)
   - 동일 연도에 여러 공정이 있으면 대상 개소와 누출 수를 합산하여 연도별 1개 객체만 생성하세요.
   - 누출 0건 또는 누출발생 시점 30일 이내 재조치 완료 후 운영기록부 기록 시 "적합".

4. 냉각탑 및 열교환기 (cooling):
   - 실제 점검 기록이 있는 경우에만 추출하고, 없으면 빈 배열 `[]`.

[🚫 환각 방지]
종합 의견(overall_opinion)은 추출된 실제 데이터만을 기반으로 작성하고, 부적합 건이 있으면 반드시 명시하세요.

[★ 지식베이스 ★]
{retrieved_knowledge if retrieved_knowledge else "기본 환경 지식 활용"}
"""
    try:
        response = client.models.generate_content(
            model='gemini-2.5-flash',
            contents=[prompt] + measure_images,
            config=types.GenerateContentConfig(
                temperature=0.0,
                response_mime_type="application/json",
                response_schema=response_schema
            )
        )

        raw_text = response.text.strip()
        parsed_data = json.loads(raw_text)

        # 💡 파이썬 후처리: 날짜 통일, 중복 제거, 기준 초과 자동 검산
        _postprocess_prevention(parsed_data, ppm_limit, eff_limit, limit_text)

        return {"parsed": parsed_data, "raw": raw_text}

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
