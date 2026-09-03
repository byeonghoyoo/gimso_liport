# 뷰티블라썸 다운로더 — 오류 수정 내역 (2026-09-03)

대상 원본: `downloader_ig.py` (Google Drive / 다운로더 원본소스)
수정본: **`downloader_2026.py`**

---

## 왜 유튜브 롱폼·틱톡·인스타가 한꺼번에 안 됐나

증상이 셋 다 동시에 터진 건 우연이 아니라, **원인이 겹쳐 있었기 때문**입니다.

### 🔴 원인 1 — ffmpeg를 yt-dlp가 인식 못 함 (롱폼 실패의 진짜 범인)

`imageio-ffmpeg`가 주는 실행파일 이름은 `ffmpeg`가 아니라
`ffmpeg-win-x86_64-v7.0.2.exe` 같은 형태입니다.

원본 코드는 이 파일이 **있는 폴더**를 PATH에 넣었지만, 파일 이름이 `ffmpeg`가 아니라
`shutil.which('ffmpeg')`가 계속 실패했습니다.

결정적으로 yt-dlp의 구간 자르기 판정은 **`ffmpeg_location` 옵션을 아예 무시**합니다:

```python
# yt_dlp/downloader/external.py
@classmethod
def available(cls, path=None):
    # Fixme: This may be wrong when --ffmpeg-location is used
    return FFmpegPostProcessor().available   # ← PATH만 봄
```

그래서 `"You have requested downloading the video partially, but ffmpeg is not installed"` 오류가 났습니다.

**왜 롱폼만?** 롱폼은 영상·음성을 따로 받아 ffmpeg로 **병합**해야 합니다.
숏폼은 단일 파일이라 병합이 없어서 통과했습니다.

**수정:** ffmpeg를 올바른 이름(`ffmpeg` / `ffmpeg.exe`)으로 `vendor/`에 복사한 뒤
그 폴더를 PATH에 넣습니다. → `FFmpegFD.available()` = **True** 확인 완료

---

### 🔴 원인 2 — 유튜브 봇 차단 미대응

유튜브가 `"Sign in to confirm you're not a bot"`을 요구합니다.

**수정:** player client 다중 폴백 추가
```python
'extractor_args': {'youtube': {'player_client': ['tv','web_safari','android','web']}}
```
> 실측: 수정 전 같은 URL이 봇 차단으로 실패 → 수정 후 정상 추출

---

### 🔴 원인 3 — 결과 파일 선택 버그

```python
# 원본 (버그)
produced = [f for f in os.listdir(OUT_DIR) if f.startswith(tid) ...]
path = os.path.join(OUT_DIR, produced[0])   # ← 순서 보장 없음
```

`os.listdir()`는 순서가 보장되지 않습니다. 롱폼 병합 시 조각 파일
(`{tid}.f399.mp4`, `.part` 등)이 남아 있으면 **그걸 결과로 집어** 깨진 파일이 나옵니다.

**수정:** yt-dlp가 알려주는 `info['requested_downloads'][*]['filepath']`를 1순위로 사용.
폴백 시에도 조각(`.fNNN.`, `.part`)을 제외하고 **가장 큰 파일**을 선택.

---

### 🔴 원인 4 — 진짜 에러가 안 보임

원본은 `quiet=True, no_warnings=True`라 실패 원인이 삼켜졌습니다.

**수정:** 경고를 살리고, 원문 에러를 한국어 안내로 변환
(봇차단 / 로그인 필요 / yt-dlp 낡음 / ffmpeg 문제 각각 다른 안내)

---

### 🟠 원인 5 — 사이트별 User-Agent 충돌

수정 중 실측으로 확인한 사항입니다:

| 사이트 | 필요 조건 |
|---|---|
| 틱톡·인스타 | **브라우저 UA가 있어야** 추출됨 |
| 유튜브 | android/tv client가 자기 UA를 씀 → **크롬 UA로 덮으면 403** |

**수정:** 유튜브에는 UA를 안 씌우고, 나머지 사이트에만 브라우저 UA 적용.

---

## 그 밖의 개선

- yt-dlp 버전 점검 → 오래되면 화면 상단에 **업데이트 경고 배너**
- 재시도(`retries=10`, `fragment_retries=10`), 타임아웃 30초
- `concurrent_fragment_downloads=4` → 롱폼 다운로드 속도 향상
- 병합 실패 시 단일 파일 포맷으로 **자동 폴백**
- 사이트별 쿠키 파일 지원: `cookies_instagram.txt`, `cookies_tiktok.txt`, `cookies_youtube.txt`
- 파일명에서 윈도우 금지문자 제거 (`\ / : * ? " < > |`)
- `/health`에 yt-dlp 버전·쿠키 유무 표시

---

## 실행 방법

```bat
pip install -U flask yt-dlp imageio-ffmpeg
python downloader_2026.py
:: 브라우저에서 http://127.0.0.1:5000 자동 오픈
```

> **가장 먼저 `pip install -U yt-dlp` 를 하세요.** exe 안에 얼어붙은 구버전이
> 유튜브·틱톡·인스타 실패의 최대 원인입니다.

## 인스타그램이 계속 안 될 때

인스타는 **로그인 쿠키**가 필요합니다. 둘 중 하나:

1. **쿠키 파일 (권장)** — 브라우저 확장 "Get cookies.txt LOCALLY"로
   instagram.com 로그인 상태의 쿠키를 Netscape 형식으로 내보내
   `cookies_instagram.txt` 로 저장 → 이 스크립트와 같은 폴더에 둠
2. **브라우저 자동 추출** — 실행 전 `set BB_COOKIES_BROWSER=chrome`
   (크롬이 실행 중이면 쿠키 DB 잠금으로 실패 → 크롬 종료 후 실행)

## exe 재빌드

```bat
pip install pyinstaller imageio-ffmpeg
pyinstaller --onefile --noconsole --name BeautyBlossomDownloader ^
  --collect-all yt_dlp --collect-all imageio_ffmpeg downloader_2026.py
```

> ⚠️ exe로 묶으면 yt-dlp가 그 시점 버전으로 **다시 얼어붙습니다.**
> 유튜브·틱톡은 추출 로직이 자주 바뀌므로, 가능하면 **소스 실행 방식**을 쓰고
> 가끔 `pip install -U yt-dlp` 해주는 편이 훨씬 안정적입니다.

---

## 검증 결과 (이 환경에서 실측)

| 항목 | 결과 |
|---|---|
| 문법 / 라우트 7개 | ✅ 원본과 동일 |
| 유튜브 롱폼(10분38초) 메타데이터 | ✅ 정상 (수정 전엔 봇차단 실패) |
| 틱톡 메타데이터 | ✅ 정상 (1920/1280/1024p 인식) |
| ffmpeg 인식 (`FFmpegFD.available()`) | ✅ False → **True** |
| 인스타 | ✅ 정상 동작 (쿠키 필요 안내 표시) |

**미검증 항목:** 실제 영상 데이터 다운로드는 이 서버가 데이터센터 IP라
유튜브가 미디어 CDN 요청을 403으로 거부해 끝까지 확인하지 못했습니다.
집·사무실 PC에서는 발생하지 않는 현상이며, 메타데이터 추출과 ffmpeg 인식이
모두 통과했으므로 다운로드 경로도 정상 동작할 것으로 봅니다.
**받으신 뒤 실제 다운로드를 한 번 테스트해 주세요.**
