# PR132 실제 시험 실패 수정 보고서

## 결론

실제 run `228f3e70-5a16-4514-9e88-603ca39fc32e`의 `verification_fail` 원인은 계산값이 아니라 wafer-map 근거 표의 필수 열 계약이 지침에 정확히 노출되지 않은 것이었다. verifier의 엄격성은 유지하고, 필수 열 계약을 코드 상수로 단일화했으며, `native.md`에 같은 열 목록을 정확히 명시했다. 첫 검증 실패 뒤 같은 turn에서 근거/아티팩트를 도구로 다시 생성한 후 재제출하도록 피드백도 보강했다.

## 변경 내용

- `harness/native_verification.py`
  - `WAFER_MAP_REQUIRED_COLUMNS`를 추가해 `wafer_map_manifest`, `wafer_map_members`, `wafer_map_cells` 필수 열의 코드상 단일 출처로 사용한다.
  - 세 표의 검증 로직은 각자 로컬에 중복돼 있던 set 대신 이 상수에서 필수 열을 가져온다.
  - 의미상 비슷하지만 계약이 다른 열 이름을 허용하지 않아 기존 검증 엄격성을 보존했다.
- `harness/instructions/native.md`
  - 세 표의 필수 열을 짧고 정확한 목록으로 명시했다.
  - `contract_version`, `group_id`, `member_count`, `numerator_bins_json`, `selection_id`, `source_result_ids_json`, `source_result_id`처럼 실제 run에서 누락된 열을 모두 포함한다.
- `harness/native_stop_gate.py`
  - 기존의 bounded 정책(첫 fail 뒤 한 번 보완하고 재검증)은 변경하지 않았다.
  - 보완 피드백에 근거/아티팩트 수정이 필요하면 관련 도구로 근거 표를 다시 생성한 뒤 최종 답변을 제출하라고 명시했다.
  - `native_hermes.py`는 매 `verification_start`마다 현재 `bridge.observations`로 `inspect_wafer_map_contracts`를 다시 실행하므로, 보완 중 새로 만든 `run_python` 결과가 두 번째 검증에 반영되는 기존 흐름을 그대로 사용한다.
- `harness/tests/test_wafer_map_aggregation_verification.py`
  - 지침의 열 목록과 코드 상수가 일치하는지 확인한다.
  - 지침에서 읽은 열 목록으로 실제 manifest/members/cells 표를 구성해 독립 재집계 verifier가 통과하는 행동 테스트를 추가했다.
  - 잘못된 계약 표 → fail 피드백 → 수정된 도구 근거 표 → pass의 전체 재시도 행동 테스트를 추가했다.

lot 합산 방식이 모호한데도 clarify하지 않은 점은 모델 행동으로 남겼으며 코드 강제, keyword/regex, 특수 분기 추가는 하지 않았다.

## TDD 및 검증 결과

- RED: 신규 테스트 최초 수집은 `WAFER_MAP_REQUIRED_COLUMNS`가 없어 `ImportError`로 실패했다.
- GREEN: 신규 계약/재시도 행동 테스트 `2 passed`.
- 관련 3개 파일 묶음: `26 passed`.
- 사용자 지정 6개 테스트 파일 전체 실행:
  - `95 passed, 1 failed`
  - 실패 1건은 `test_native_controller_pins_engine_and_restores_history`이며, Seatbelt가 `localhost:27017` Mongo 연결을 `Operation not permitted`로 차단해 `HarnessStore.setup()`에서 실패했다. 이번 변경 코드에 진입하기 전의 환경 실패다.
- 위 Mongo 의존 1건만 제외한 동일 6개 파일 재실행: `95 passed, 1 deselected`.
- 대상 Python `py_compile` 통과.
- 대상 파일 `git diff --check` 통과.
- engine MD5: `abf3e2ac16b22d95b9ee30b4cd114c27`.
- `harness/runtime/worker.py` SHA-256: `c7a9e64cad33e44ccafa491ce77b0c400a134294759c78f5064eb7aba409f3d2`.
- `harness/tools/python_tools.py` SHA-256: `56a94ae6a3f4d0d61e7f2ae7eb25079460c93db8cf7d308d98169478dd4623a4`.
- `harness/engine`, `harness/runtime/worker.py`, `harness/tools/python_tools.py`, `scripts`에는 diff가 없다.

## 준수 사항과 한계

- 기존 미커밋 변경을 보존했다.
- git add/commit/reset/삭제를 수행하지 않았다.
- `.env`와 비밀을 읽거나 출력하지 않았다.
- 서버 기동, 실제 모델 호출, 실제 DB 호출은 수행하지 않았다.
- 따라서 수정 후 Seatbelt live model run은 이번 검증 범위에 포함되지 않는다. 대신 요청된 오프라인 행동 테스트로 계약 생성과 재시도 경로를 재현했다.
