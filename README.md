# Stock8

한국투자증권(KIS) 계좌와 FireGate를 연결하는 개인용 주식 자동화 시스템입니다. 무한매수(ETF 분할 매수), 국내·미국 단타, 거래 이력과 손익 화면을 WIZ/Season 서버와 Angular 화면으로 구성했습니다.

> **주의**
> - 실제 주문을 보낼 수 있는 소프트웨어입니다. 자동매매에는 손실 위험이 있으며, 투자 권유나 수익 보장이 아닙니다.
> - 모의투자(PAPER)로 먼저 확인하세요. 사용 결과에 대한 책임은 사용자에게 있습니다.
> - 운영 저장소에서 개인 기록을 뺀 사본입니다. 실계좌 기록에서 만든 회귀 테스트와 연구 기록은 들어 있지 않습니다.

## 주요 화면

| 화면 | 경로 | 역할 |
|---|---|---|
| 대시보드 | `/dashboard` | 자산, 기간별 손익, 사이클·자동매매 상태 |
| 무한매수 | `/infinite-buy` | FireGate 연결, 사이클·주문 계획 동기화, LOC 운용 |
| 거래 이력 | `/history` | 증권사 체결 대조, 실현손익, 복기 |
| 설정 | `/settings` | 계정 전환, API 및 운용 설정 |
| 국내 단타 | `/daytrade` | 관리자용 추천·예산·진입·청산 감시 |
| 미국 단타 | `/daytrade/us` | 관리자용 미국장 후보·시장시간·USD 예산 |
| 시뮬레이션 | `/simulation` | 전략 연구·백테스트 |

처음 가입한 계정이 관리자가 됩니다. 외부에 여는 서버라면 본인이 먼저 가입하세요.

## 안전 원칙

- OFF 상태에서는 자동 진입·청산·정정·취소를 하지 않습니다. 이미 증권사에 접수된 주문은 OFF로 바꿔도 취소되지 않습니다.
- 조회 실패를 "주문 없음"이나 "잔고 0"으로 취급하지 않습니다. 접수 여부를 모르는 주문은 다시 보내지 않습니다.
- 모든 KIS 일반 주문은 접수·체결·잔고·로컬 기록과 대조합니다. 맞지 않는 종목은 확인 전까지 신규 매수만 보류합니다.
- 종목 잠금, 예산, 시장시간, 전략 소유권을 주문 경로에서 검사합니다.

## 실행

Docker로 띄우는 방법은 [배포 문서](docs/deployment.md)를 참고하세요. `.env.example`을 `.env`로 복사한 뒤 값을 채웁니다.

- `STOCK8_CONFIG_KEY`: 증권사 키를 암호화하는 Fernet 키입니다. 잃어버리면 API 키를 다시 입력해야 합니다.
- `FIRE_GATE_API_KEY`: FireGate 연결에 쓰는 Firebase 웹 키입니다. 저장소에는 들어 있지 않습니다. 브라우저 로그인까지 쓰려면 `src/app/page.infinitebuy/view.ts`의 `apiKey`도 채워야 합니다.

## 테스트

네트워크와 증권사 키를 쓰지 않습니다.

```bash
python -m pip install -r requirements.txt
python -X utf8 -m unittest discover -s tests -p "test*.py"
```

## 코드 구조

```text
src/app/                  화면별 view.ts / view.pug / api.py
src/portal/trading/model/ 계정, 주문 정책, 손익 저장, 스케줄러
  struct/                 KIS, FireGate, 무한매수·단타 엔진
  db/                     사이클, 체결, 설정, 스냅샷 스키마
tests/                    단위 테스트
docs/                     전략·배포 문서
```

- [트레이딩 패키지](src/portal/trading/README.md)
- [단타 구조](docs/daytrade/architecture.md), [전략 정리](docs/daytrade/strategy-playbook.md)
- [국내 장마감 보호 매도](docs/daytrade/ks/close-guard.md), [미국 청산 주문](docs/daytrade/us/exit-orders.md)
- [사용자 안내서](docs/user-guide/README.md)

API 키, 토큰, 계좌번호, `data/`, `config/`, `.env`는 커밋하지 마세요.
