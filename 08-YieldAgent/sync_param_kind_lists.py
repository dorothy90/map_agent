"""DF_DIE_TO_WF_YLD에 실제로 있는 PARAM 목록에 맞춰 두 파라미터 테이블을 채운다.

- DF_ALL_PARA_PRB: 없는 (LOT_CD, 공정, PARAM)을 추가. PARAM_SEQNO는 (LOT_CD, 공정)별 최댓값 다음부터,
  새로 넣는 행의 YIELD_TABLE은 'x'(기존 수율표 구성 유지). 테스트용 더미, 업무 확정값 아님.
- DF_WF_LEGEND_WT_ACTIVEPARAM_V2: 없는 (LOT_CD, PROCESS, WT_PARAM)을 추가.
- PARAM_KIND_CD: 괄호가 있는 X(Y) 형태와 pass bin(PT1H, PT1C), CFTA는 B, 나머지는 I.
기존 행은 지우거나 바꾸지 않는다. 여러 번 돌려도 결과가 같다.
"""
from seed_all_para_prb import get_oracle_connection

BIN_NAMES = {"PT1H", "PT1C", "CFTA"}


def kind(param: str) -> str:
    return "B" if "(" in param or param in BIN_NAMES else "I"


def main() -> None:
    conn = get_oracle_connection()
    cur = conn.cursor()
    cur.execute("SELECT DISTINCT LOT_CD, PROCESS, PARAM FROM DF_DIE_TO_WF_YLD ORDER BY 1, 2, 3")
    real = cur.fetchall()

    cur.execute("SELECT LOT_CD, PROC_GBN_CD, PARAM_NM, PARAM_SEQNO FROM DF_ALL_PARA_PRB")
    existing = cur.fetchall()
    have = {(l, p, n) for l, p, n, _ in existing}
    next_seq: dict = {}
    for l, p, _, s in existing:
        next_seq[(l, p)] = max(next_seq.get((l, p), 0), int(s))
    add_all = []
    for lot, process, param in real:
        proc = process.replace(" TEST", "")
        if (lot, proc, param) in have:
            continue
        next_seq[(lot, proc)] = next_seq.get((lot, proc), 0) + 1
        add_all.append((lot, proc, "x", param, next_seq[(lot, proc)], kind(param)))
    if add_all:
        cur.executemany(
            "INSERT INTO DF_ALL_PARA_PRB (LOT_CD, PROC_GBN_CD, YIELD_TABLE, PARAM_NM, PARAM_SEQNO, PARAM_KIND_CD) "
            "VALUES (:1, :2, :3, :4, :5, :6)", add_all)

    cur.execute("SELECT LOT_CD, PROCESS, WT_PARAM FROM DF_WF_LEGEND_WT_ACTIVEPARAM_V2")
    have_v2 = set(cur.fetchall())
    add_v2 = [(l, p, n, kind(n)) for l, p, n in real if (l, p, n) not in have_v2]
    if add_v2:
        cur.executemany(
            "INSERT INTO DF_WF_LEGEND_WT_ACTIVEPARAM_V2 (LOT_CD, PROCESS, WT_PARAM, PARAM_KIND_CD) "
            "VALUES (:1, :2, :3, :4)", add_v2)
    conn.commit()
    print("DF_ALL_PARA_PRB added", len(add_all), "| ACTIVEPARAM_V2 added", len(add_v2))

    for table, proc_col, name_col in (("DF_ALL_PARA_PRB", "PROC_GBN_CD", "PARAM_NM"),
                                      ("DF_WF_LEGEND_WT_ACTIVEPARAM_V2", "PROCESS", "WT_PARAM")):
        cur.execute(f"SELECT LOT_CD, {proc_col}, PARAM_KIND_CD, COUNT(*) FROM {table} "
                    "GROUP BY LOT_CD, " + proc_col + ", PARAM_KIND_CD ORDER BY 1, 2, 3")
        print(table, cur.fetchall())
        cur.execute(f"SELECT COUNT(*) FROM {table}")
        print(table, "total", cur.fetchone()[0])
    # 실제 데이터와 정확히 같은지 확인
    cur.execute("SELECT LOT_CD, PROC_GBN_CD || ' TEST', PARAM_NM FROM DF_ALL_PARA_PRB")
    a = set(cur.fetchall())
    cur.execute("SELECT LOT_CD, PROCESS, WT_PARAM FROM DF_WF_LEGEND_WT_ACTIVEPARAM_V2")
    b = set(cur.fetchall())
    r = set(real)
    print("ALL_PARA == real:", a == r, "| V2 == real:", b == r)


if __name__ == "__main__":
    main()
