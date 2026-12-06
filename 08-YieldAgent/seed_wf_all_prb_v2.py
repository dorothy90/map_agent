"""DF_WF_ALL_PRB_V2 테스트용 더미 적재 (대환 님 지시, 업무 확정값 아님).

DF_DIE_TO_WF_YLD 한 행당 한 행. ALIAS_LOT_ID=원본 LOTID, ALIAS_LOT_ID_N=ALIAS_LOT_ID.WF_ID,
LOT_ID=ALIAS_LOT_ID 또는 첨자 하나가 붙은 스플릿 lot, GORUPKEY=LOT_ID.WF_ID. LOT_CD, LOT_ID, WFID, PROCESS, PARAM_NM, VALUE,
MEASURETIME_START, YEAR, MONTH, WEEK_HYNIX는 원본을 옮기고, PARAM_SEQNO와
BINITEM(PARAM_KIND_CD)은 DF_ALL_PARA_PRB에서 가져온다. 나머지 컬럼은 lot·wafer
해시로 만든 결정적 더미다. 테이블을 비운 뒤 다시 채우므로 여러 번 돌려도 결과가 같다.
"""
from seed_all_para_prb import get_oracle_connection

H = "ORA_HASH(y.LOTID || '/' || y.WFID, 999, {seed})"
AREA = ["T_ET", "B_EB", "L_EL", "R_ER", "LT_ELT", "LB_ELB", "RT_ERT", "RB_ERB", "C1_C2", "C3_C4", "E1", "E1_E2"]
area_sql = ",\n    ".join(
    f"ROUND(y.VALUE * (0.95 + MOD({H.format(seed=i + 10)}, 11) / 100), 12)" for i in range(len(AREA))
)

# LOT_ID: 기본은 ALIAS_LOT_ID와 같고, 다섯 lot 중 하나꼴로 일부 wafer를
# 첨자 하나('A')가 붙은 스플릿 lot으로 만든다(더미).
LOT_ID_SQL = (
    "CASE WHEN MOD(ORA_HASH(y.LOTID, 999, 20), 5) = 0 "
    "AND MOD(ORA_HASH(y.LOTID || '/' || y.WFID, 999, 21), 2) = 0 "
    "THEN y.LOTID || 'A' ELSE y.LOTID END"
)

SQL = f"""
INSERT /*+ APPEND */ INTO DF_WF_ALL_PRB_V2 (
    ALIAS_LOT_ID_N, LOT_ID, ALIAS_LOT_ID, GORUPKEY, WFID, PRODUCT,
    MEASURETIME_START, MEASURETIME_END, SYSTEM_ID, P_CARD_ID, T_FLOW, REMARK,
    PARAM_SEQNO, PROCESS, PARAM_NM, VALUE, LOT_CD, BINITEM,
    YEAR, MONTH, DAY, WEEK_HYNIX, WEEK_IN_MONTH_HYNIX, WEEK_IN_HYNIX_6,
    {", ".join(AREA)},
    AREA_STATUS, LAST_UPDATE, REPAIR_VAL, REJ_YN, TESTER_MODEL, TESTER_MAKER)
SELECT
    y.LOTID || '.' || LPAD(y.WFID, 2, '0'),
    {LOT_ID_SQL},
    y.LOTID,
    {LOT_ID_SQL} || '.' || LPAD(y.WFID, 2, '0'),
    y.WFID,
    y.LOT_CD,
    y.MEASURETIME_START,
    y.MEASURETIME_START + NUMTODSINTERVAL(20 + MOD({H.format(seed=1)}, 40), 'MINUTE'),
    'SYS' || LPAD(MOD({H.format(seed=2)}, 8) + 1, 2, '0'),
    'PC' || LPAD(MOD({H.format(seed=3)}, 20) + 1, 3, '0'),
    REPLACE(y.PROCESS, ' TEST', '') || '_FLOW',
    NULL,
    p.PARAM_SEQNO,
    y.PROCESS,
    y.PARAM,
    y.VALUE,
    y.LOT_CD,
    p.PARAM_KIND_CD,
    y.YEAR,
    y.MONTH,
    EXTRACT(DAY FROM y.MEASURETIME_START),
    y.WEEK,
    TO_CHAR(y.MEASURETIME_START, 'MM') || '-' || TO_CHAR(y.MEASURETIME_START, 'W'),
    TO_CHAR(y.MEASURETIME_START, 'W'),
    {area_sql},
    'NORMAL',
    SYSTIMESTAMP,
    0,
    'N',
    CASE MOD({H.format(seed=4)}, 2) WHEN 0 THEN 'TM-A' ELSE 'TM-B' END,
    CASE MOD({H.format(seed=4)}, 2) WHEN 0 THEN 'MAKER-A' ELSE 'MAKER-B' END
FROM DF_DIE_TO_WF_YLD y
LEFT JOIN DF_ALL_PARA_PRB p
  ON p.LOT_CD = y.LOT_CD AND p.PROC_GBN_CD || ' TEST' = y.PROCESS AND p.PARAM_NM = y.PARAM
"""


def main() -> None:
    conn = get_oracle_connection()
    conn.call_timeout = 600_000
    cur = conn.cursor()
    cur.execute("TRUNCATE TABLE DF_WF_ALL_PRB_V2")
    cur.execute(SQL)
    print("inserted", cur.rowcount)
    conn.commit()
    cur.execute("SELECT COUNT(*), COUNT(PARAM_SEQNO), COUNT(BINITEM) FROM DF_WF_ALL_PRB_V2")
    print("rows / seqno / binitem", cur.fetchone())


if __name__ == "__main__":
    main()
