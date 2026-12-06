# PR132 구현 보고서

## 변경 파일과 요약

- `harness/instructions/native.md`, `domain-notes.md`, `verifier.md`: cummap의 좌표별 `fail_count / observation_count`, missing/NaN, 단일 wafer 0/1, bin 분자, 선택 집합/명시 그룹, lot 결합 clarify, 재측정, 구조화 근거와 독립 검증 계약을 명시했다.
- `harness/tools/load_wafer_maps.py`: 선택 필터와 집계 그룹이 별개라는 설명만 추가했다. 기능은 변경하지 않았다.
- `harness/skills/wafer-map-analysis/SKILL.md`: 현재 `load_wafer_maps + run_python` 흐름에 맞춰 최소 갱신했다.
- `harness/native_verification.py`: `wafer-map-evidence/v1` 계약 검증을 추가했다. 원본 measurement/좌표에서 구성원·분자·분모·rate를 독립 계산하고 누락/중복/변조/근거 없음을 판정한다.
- `harness/native_hermes.py`: host 구조 판정을 verifier 입력과 최종 판정에 연결했다. 동일 원본의 최신 수정 map이 이전 draft를 대체한다.
- `harness/tests/test_wafer_map_aggregation_verification.py`, `test_instructions.py`, `test_load_wafer_maps.py`: 손계산 행동 fixture와 지침/설명 계약 검사를 추가했다.

기존 미커밋 변경은 보존했으며 git add/commit/push/reset/삭제를 수행하지 않았다.

## 테스트 결과

- RED: 신규 테스트 최초 실행은 `ImportError: inspect_wafer_map_contracts`로 실패했다. host 강제 판정 테스트도 최초에는 `ImportError: enforce_wafer_map_contract_review`로 실패했다.
- GREEN: 신규 행동 테스트 10개 통과. fail/pass/missing=`1/2`, 미관측 NaN, 단일 wafer 0/1, bin 집합, 명시/임의 그룹, 여러 lot, 음수·비대칭 좌표, 중복 좌표 거절/재측정 허용, 변조 분자·분모·rate/구성원/그룹 거절, pr130형 plot-only 거절, 정상 수정 결과 통과를 포함한다.
- 관련 회귀 최종: `141 passed, 1 deselected`. Mongo 의존 1건만 제외했다.
- 전체 `harness/tests`: `1617 passed, 275 failed, 1 skipped, 3 xfailed`. localhost Mongo가 sandbox에서 `Operation not permitted`라 DB 통합군이 실패했고, 기존 registry/tool parity 상태와 pytest async plugin 부재 실패도 포함됐다. 이번 변경으로 발견한 `native_pr5` 메타데이터 shape 회귀는 수정 후 관련 묶음에서 통과했다.
- 대상 Python `py_compile` 및 `git diff --check` 통과.
- `bash ~/pr88/engine_md5.sh` = `abf3e2ac16b22d95b9ee30b4cd114c27`. `harness/runtime/worker.py`와 `harness/tools/python_tools.py` SHA-256은 작업 전 기록과 동일하다. engine, runtime worker, python_tools, scripts는 수정하지 않았다.

## 한계

- 사용자 금지 조건에 따라 서버 기동, 실제 DB 조회, 실제 모델 호출은 수행하지 않았다. 실제 질문의 live model E2E는 부모 실행 환경에서 별도 확인이 필요하다.
- 자연어 요청과 선택/그룹, lot 결합, cummap/binmap 의도의 의미 일치는 verifier가 판단한다. host 검사는 구조화 원본·구성원·좌표 산술을 결정적으로 검증하고 근거 없는 map의 publication을 막는다.
- sandbox가 localhost Mongo를 차단해 전체 DB 통합 suite의 GREEN은 확인하지 못했다.
- 요청한 `~/pr132/impl_report.md`는 workspace 밖이라 쓰기 정책이 거절했다. 동일 내용을 이 repo 내부 파일에 저장했다.
