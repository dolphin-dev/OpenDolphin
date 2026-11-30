#!/usr/bin/env python3
"""ORCA (WebORCA) の受付を OpenDolphin の PVT サーバーへ中継する。

WebORCA には受付を CLAIM で送信する機能（9000 CLAIM接続情報）がないため、
日レセ API で受付一覧を定期的に取得し、OpenDolphin の PVTBuilder が読める
CLAIM(MML) 形式に変換して PVT サーバー（既定ポート 5002）へ送る。

標準ライブラリのみで動作する。設定は環境変数で与える。
"""

import base64
import datetime as dt
import json
import logging
import os
import socket
import time
import urllib.request
import uuid
import xml.etree.ElementTree as ET
from xml.sax.saxutils import escape

ORCA_URL = os.environ.get("ORCA_URL", "http://orca:8000").rstrip("/")
ORCA_USER = os.environ.get("ORCA_USER", "ormaster")
ORCA_PASSWORD = os.environ.get("ORCA_PASSWORD", "")
PVT_HOST = os.environ.get("PVT_HOST", "dolphin-server")
PVT_PORT = int(os.environ.get("PVT_PORT", "5002"))
JMARI_CODE = os.environ.get("JMARI_CODE", "JPN000000000000")
INTERVAL = int(os.environ.get("POLL_INTERVAL", "10"))
STATE_FILE = os.environ.get("STATE_FILE", "/data/sent.json")

EOT, ACK = b"\x04", b"\x06"

log = logging.getLogger("orca-pvt-bridge")


# ---------------------------------------------------------------- ORCA API
def _auth_header():
    token = base64.b64encode(f"{ORCA_USER}:{ORCA_PASSWORD}".encode()).decode()
    return {"Authorization": f"Basic {token}"}


def orca_request(path, body=None):
    headers = _auth_header()
    data = None
    if body is not None:
        data = body.encode("utf-8")
        headers["Content-Type"] = "application/xml"
    req = urllib.request.Request(ORCA_URL + path, data=data, headers=headers,
                                 method="POST" if data else "GET")
    with urllib.request.urlopen(req, timeout=30) as res:
        return ET.fromstring(res.read())


def text(elem, tag, default=""):
    if elem is None:
        return default
    found = elem.find(".//" + tag)
    return found.text.strip() if found is not None and found.text else default


def fetch_accepts(date):
    """当日の受付一覧（会計前・会計済の全件）を返す。"""
    body = ('<data><acceptlstreq type="record">'
            f'<Acceptance_Date type="string">{date}</Acceptance_Date>'
            '</acceptlstreq></data>')
    root = orca_request("/api/api01rv2/acceptlstv2?class=03", body)
    result = text(root, "Api_Result")
    if result == "21":          # 対象の受付なし
        return []
    if result not in ("00", "0000"):
        raise RuntimeError(f"acceptlstv2 Api_Result={result} {text(root, 'Api_Result_Message')}")
    return root.findall(".//Acceptlst_Information_child")


def fetch_patient(patient_id):
    root = orca_request(f"/api/api01rv2/patientgetv2?id={patient_id}")
    result = text(root, "Api_Result")
    if result not in ("00", "0000"):
        raise RuntimeError(f"patientgetv2 Api_Result={result} {text(root, 'Api_Result_Message')}")
    return root.find(".//Patient_Information")


# ---------------------------------------------------------------- MML build
NS = {
    "mmlCm": "http://www.medxml.net/MML/SharedComponent/Common/1.0",
    "mmlNm": "http://www.medxml.net/MML/SharedComponent/Name/1.0",
    "mmlFc": "http://www.medxml.net/MML/SharedComponent/Facility/1.0",
    "mmlDp": "http://www.medxml.net/MML/SharedComponent/Department/1.0",
    "mmlAd": "http://www.medxml.net/MML/SharedComponent/Address/1.0",
    "mmlPh": "http://www.medxml.net/MML/SharedComponent/Phone/1.0",
    "mmlPsi": "http://www.medxml.net/MML/SharedComponent/PersonalizedInfo/1.0",
    "mmlCi": "http://www.medxml.net/MML/SharedComponent/CreatorInfo/1.0",
    "mmlPi": "http://www.medxml.net/MML/ContentModule/PatientInfo/1.0",
    "mmlHi": "http://www.medxml.net/MML/ContentModule/HealthInsurance/1.1",
    "mmlSc": "http://www.medxml.net/MML/SharedComponent/Security/1.0",
    "claim": "http://www.medxml.net/claim/claimModule/2.1",
}


def e(value):
    return escape(value or "")


def split_name(whole):
    parts = (whole or "").replace("　", " ").split(" ", 1)
    return parts[0], parts[1] if len(parts) > 1 else ""


def creator_info(doctor_id, doctor_name, dept_code, dept_name):
    return f"""<mmlCi:CreatorInfo>
<mmlPsi:PersonalizedInfo>
<mmlCm:Id mmlCm:type="facility" mmlCm:tableId="dolphinUsers">{e(doctor_id)}</mmlCm:Id>
<mmlPsi:personName><mmlNm:Name><mmlNm:fullname>{e(doctor_name)}</mmlNm:fullname></mmlNm:Name></mmlPsi:personName>
<mmlFc:Facility><mmlFc:name>{e(JMARI_CODE)}</mmlFc:name><mmlCm:Id mmlCm:type="JMARI" mmlCm:tableId="MML0027">{e(JMARI_CODE)}</mmlCm:Id></mmlFc:Facility>
<mmlDp:Department><mmlDp:name>{e(dept_name)}</mmlDp:name><mmlCm:Id mmlCm:type="medical" mmlCm:tableId="MML0029">{e(dept_code)}</mmlCm:Id></mmlDp:Department>
</mmlPsi:PersonalizedInfo>
<mmlCi:creatorLicense mmlCi:tableId="MML0026">doctor</mmlCi:creatorLicense>
</mmlCi:CreatorInfo>"""


def patient_module(pt):
    pid = text(pt, "Patient_ID")
    name = text(pt, "WholeName")
    kana = text(pt, "WholeName_inKana")
    fam, giv = split_name(name)
    kfam, kgiv = split_name(kana)
    sex = {"1": "male", "2": "female"}.get(text(pt, "Sex"), "unknown")
    addr = pt.find("Home_Address_Information")
    full_addr = (text(addr, "WholeAddress1") + text(addr, "WholeAddress2")).strip()
    zipcode = text(addr, "Address_ZipCode")
    if len(zipcode) == 7 and zipcode.isdigit():
        zipcode = zipcode[:3] + "-" + zipcode[3:]
    phone = text(addr, "PhoneNumber1")
    address_xml = ""
    if full_addr:
        address_xml = (f'<mmlPi:addresses><mmlAd:Address mmlAd:repCode="I" mmlAd:addressClass="home" '
                       f'mmlAd:tableId="MML0025"><mmlAd:full>{e(full_addr)}</mmlAd:full>'
                       f'<mmlAd:zip>{e(zipcode)}</mmlAd:zip></mmlAd:Address></mmlPi:addresses>')
    phone_xml = ""
    if phone:
        phone_xml = (f'<mmlPi:phones><mmlPh:Phone mmlPh:telEquipType="PH">'
                     f'<mmlPh:memo>{e(phone)}</mmlPh:memo></mmlPh:Phone></mmlPi:phones>')
    return f"""<MmlModuleItem>
<docInfo contentModuleType="patientInfo"><docId><uid>{uuid.uuid4().hex}</uid></docId></docInfo>
<content><mmlPi:PatientModule>
<mmlPi:uniqueInfo><mmlPi:masterId><mmlCm:Id mmlCm:type="facility" mmlCm:tableId="MML0024">{e(pid)}</mmlCm:Id></mmlPi:masterId></mmlPi:uniqueInfo>
<mmlPi:personName>
<mmlNm:Name mmlNm:repCode="P" mmlNm:tableId="MML0025"><mmlNm:family>{e(kfam)}</mmlNm:family><mmlNm:given>{e(kgiv)}</mmlNm:given><mmlNm:fullname>{e(kana)}</mmlNm:fullname></mmlNm:Name>
<mmlNm:Name mmlNm:repCode="I" mmlNm:tableId="MML0025"><mmlNm:family>{e(fam)}</mmlNm:family><mmlNm:given>{e(giv)}</mmlNm:given><mmlNm:fullname>{e(name)}</mmlNm:fullname></mmlNm:Name>
</mmlPi:personName>
<mmlPi:birthday>{e(text(pt, "BirthDate"))}</mmlPi:birthday>
<mmlPi:sex>{sex}</mmlPi:sex>
{address_xml}
{phone_xml}
</mmlPi:PatientModule></content>
</MmlModuleItem>"""


def insurance_module(ins, ins_uid):
    pclass = text(ins, "InsuranceProvider_Class")
    pname = text(ins, "InsuranceProvider_WholeName") or ("自費" if pclass.startswith("9") else "")
    rate = text(ins, "InsuranceCombination_Rate_Outpatient")
    rate_in = text(ins, "InsuranceCombination_Rate_Admission") or rate
    family = "true" if text(ins, "RelationToInsuredPerson") == "1" else "false"
    return f"""<MmlModuleItem>
<docInfo contentModuleType="healthInsurance"><docId><uid>{e(ins_uid)}</uid></docId></docInfo>
<content><mmlHi:HealthInsuranceModule mmlHi:countryType="JPN">
<mmlHi:insuranceClass mmlHi:ClassCode="{e(pclass)}" mmlHi:tableId="JPN0001">{e(pname)}</mmlHi:insuranceClass>
<mmlHi:insuranceNumber>{e(text(ins, "InsuranceProvider_Number"))}</mmlHi:insuranceNumber>
<mmlHi:clientId><mmlHi:group>{e(text(ins, "HealthInsuredPerson_Symbol"))}</mmlHi:group><mmlHi:number>{e(text(ins, "HealthInsuredPerson_Number"))}</mmlHi:number></mmlHi:clientId>
<mmlHi:familyClass>{family}</mmlHi:familyClass>
<mmlHi:startDate>{e(text(ins, "Certificate_StartDate"))}</mmlHi:startDate>
<mmlHi:expiredDate>{e(text(ins, "Certificate_ExpiredDate"))}</mmlHi:expiredDate>
<mmlHi:paymentInRatio>{e(rate_in)}</mmlHi:paymentInRatio>
<mmlHi:paymentOutRatio>{e(rate)}</mmlHi:paymentOutRatio>
</mmlHi:HealthInsuranceModule></content>
</MmlModuleItem>"""


def claim_module(acc, date, ins_uid, creator):
    regist_time = f"{date}T{text(acc, 'Acceptance_Time') or '00:00:00'}"
    memo = text(acc, "Acceptance_Memo") or text(acc, "Medical_Information_Name")
    return f"""<MmlModuleItem>
<docInfo contentModuleType="claim"><docId><uid>{uuid.uuid4().hex}</uid></docId>{creator}</docInfo>
<content><claim:ClaimModule>
<claim:information claim:status="regist" claim:registTime="{e(regist_time)}" claim:admitFlag="false" claim:insuranceUid="{e(ins_uid)}">
<claim:appoint><claim:memo>{e(memo)}</claim:memo></claim:appoint>
</claim:information>
</claim:ClaimModule></content>
</MmlModuleItem>"""


def build_pvt_xml(acc, pt, date):
    combo = text(acc, "Insurance_Combination_Number")
    chosen = None
    for ins in pt.findall(".//HealthInsurance_Information_child"):
        if text(ins, "Insurance_Combination_Number") == combo:
            chosen = ins
            break
    creator = creator_info(text(acc, "Physician_Code"), text(acc, "Physician_WholeName"),
                           text(acc, "Department_Code"), text(acc, "Department_WholeName"))
    ins_uid = uuid.uuid4().hex
    modules = [patient_module(pt)]
    if chosen is not None:
        modules.append(insurance_module(chosen, ins_uid))
    modules.append(claim_module(acc, date, ins_uid, creator))
    ns = " ".join(f'xmlns:{k}="{v}"' for k, v in NS.items())
    return (f'<?xml version="1.0" encoding="UTF-8"?>\n<Mml {ns} version="2.3" createDate="'
            f'{dt.datetime.now().strftime("%Y-%m-%dT%H:%M:%S")}">\n'
            f'<MmlHeader><mmlCi:CreatorInfo/><masterId><mmlCm:Id>{e(text(pt, "Patient_ID"))}</mmlCm:Id></masterId>'
            f'<toc><tocItem>{NS["mmlPi"]}</tocItem><tocItem>{NS["mmlHi"]}</tocItem><tocItem>{NS["claim"]}</tocItem></toc></MmlHeader>\n'
            f'<MmlBody>\n{"".join(modules)}\n</MmlBody>\n</Mml>')


# ---------------------------------------------------------------- PVT send
def send_pvt(xml):
    with socket.create_connection((PVT_HOST, PVT_PORT), timeout=30) as sock:
        sock.sendall(xml.encode("utf-8") + EOT)
        reply = sock.recv(1)
    if reply != ACK:
        raise RuntimeError(f"PVT server replied {reply!r} (expected ACK)")


# ---------------------------------------------------------------- state
def load_state():
    try:
        with open(STATE_FILE, encoding="utf-8") as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def save_state(state):
    os.makedirs(os.path.dirname(STATE_FILE) or ".", exist_ok=True)
    tmp = STATE_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False)
    os.replace(tmp, STATE_FILE)


def poll_once(state):
    today = dt.date.today().isoformat()
    sent = set(state.get(today, []))
    for acc in fetch_accepts(today):
        pid = text(acc, "Patient_ID")
        key = f"{text(acc, 'Acceptance_Id')}:{pid}"
        if key in sent:
            continue
        pt = fetch_patient(pid)
        send_pvt(build_pvt_xml(acc, pt, today))
        sent.add(key)
        state[today] = sorted(sent)
        save_state(state)
        log.info("受付を送信しました: 患者ID=%s 受付ID=%s %s", pid,
                 text(acc, "Acceptance_Id"), text(acc, "WholeName"))
    # 古い日付の記録は捨てる
    for day in [d for d in state if d != today]:
        del state[day]


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    log.info("開始: ORCA=%s -> PVT=%s:%d (間隔 %d 秒)", ORCA_URL, PVT_HOST, PVT_PORT, INTERVAL)
    state = load_state()
    while True:
        try:
            poll_once(state)
        except Exception as ex:  # noqa: BLE001 - 常駐プロセスなので記録して継続する
            log.warning("処理に失敗しました: %s", ex)
        time.sleep(INTERVAL)


if __name__ == "__main__":
    main()
