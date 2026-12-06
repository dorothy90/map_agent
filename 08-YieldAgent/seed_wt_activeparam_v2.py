"""DF_WF_LEGEND_WT_ACTIVEPARAM_V2 테스트용 더미 적재.

DF_ALL_PARA_PRB의 (LOT_CD, PROC_GBN_CD, PARAM_NM, PARAM_KIND_CD)를 옮겨 넣는다.
PROCESS는 DF_DIE_TO_WF_YLD 표기('PT1H TEST', 'PT1C TEST')를 쓴다. 업무 확정값 아님.
"""
from seed_all_para_prb import get_oracle_connection

SQL = """
INSERT INTO DF_WF_LEGEND_WT_ACTIVEPARAM_V2 (LOT_CD, PROCESS, WT_PARAM, PARAM_KIND_CD)
SELECT p.LOT_CD, p.PROC_GBN_CD || ' TEST', p.PARAM_NM, p.PARAM_KIND_CD
FROM DF_ALL_PARA_PRB p
WHERE NOT EXISTS (
    SELECT 1 FROM DF_WF_LEGEND_WT_ACTIVEPARAM_V2 t
    WHERE t.LOT_CD = p.LOT_CD AND t.PROCESS = p.PROC_GBN_CD || ' TEST' AND t.WT_PARAM = p.PARAM_NM
)
"""

def main():
    conn = get_oracle_connection()
    cur = conn.cursor()
    cur.execute(SQL)
    print("inserted", cur.rowcount)
    conn.commit()
    cur.execute("SELECT LOT_CD, PROCESS, PARAM_KIND_CD, COUNT(*) FROM DF_WF_LEGEND_WT_ACTIVEPARAM_V2 GROUP BY LOT_CD, PROCESS, PARAM_KIND_CD ORDER BY 1, 2, 3")
    for row in cur:
        print(row)

if __name__ == "__main__":
    main()
