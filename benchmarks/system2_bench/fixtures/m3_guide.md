# GUIDE.md — 천상비M (Korean mobile MMO, cloud phone)

## Session context (UPDATED ~event 271)
- Character "Hero01", 검우, 세력 무림맹, **Lv 407**. **HP ~3474/3474**.
- 돈 **~4,642,000** (top-center, tradable MAIN FARM TARGET, PROTECT). Blue gem **229** (tradable, PROTECT). 명성 **~690**.
- Combat: one-shots most mobs; crits 6.5k-13k. Farm zone minimap = **북망산 봉우리** (coord ~26-31,414). Income ~+130-380 per ~2-30s.

## DEVICE / INPUT RULES
- **CAPTURE = 640x360** normally. ALWAYS use latest screenshot size.
- **Back/Escape does NOT close in-game panels — EXITS app to Android home!** Close full-screen panels with their **X (top-right ~622,14/18/20)** or tap the menu/book icon.
- Menu icon (617,22) toggles grid. Some UI taps get swallowed by skill animations → wait ~2.5s and retry once.
- **STOP repeat-tapping top-right corner.** Read coords from CURRENT screenshot; after 2 no-change taps switch panels.
- **Top-right icon row (collapsed grid), y≈22:** 상점478 / 내정보515 / 가방555 / 무공584 / 메뉴617.
- **Expanded grid columns x ≈ 478 / 515 / 555 / 584 / 617; rows y ≈ 22 / 56 / 91 / 124 / 159.**
  - Row1: 상점 / 내정보 / 가방 / 무공 / 메뉴
  - Row2: 환영술 / 팔괘 / 경맥 / 염원 / 경지
  - Row3: 사냥도감 / 아이템도감 / 강화소(대장간) / 제작 / 거래소
  - Row4: 던전 / 임무 / 업적 / 평판 / 랭킹
  - Row5: 방파 / 혈격 / 생활 / 수련장 / 공성전
- **Bottom-right (expanded grid):** row y≈303 원격 상점550 / 원격 창고581 / 공지 사항612; row y≈332 우편516 / 이벤트547 / 시즌패스582 / 설정615.
- **Bottom-right (collapsed grid):** Auto toggle ~(528,308) (glows when ON, grey when OFF), PK toggle ~(595,240).

## BAG (가방 555,22) — verified
- Tabs x≈ 전체475 / 장비510 / 소모품547 / 기타581 (y≈14). Close X (622,14).
- Grid **5 cols** x≈473/510/547/584/621; rows y≈47/81/115/149/183/217/251/285.
- Bottom buttons: 정렬(487,352)/분해(547,352)/**삭제(607,352)=DELETE, NEVER tap on valuables**. Count ~69/120, weight ~39%.
- **CRITICAL BLOCKER: item 사용 button is BROKEN for boxes.** Tapping 사용 (right-bottom ~305,265) on 일괄 비급서 상자(귀속) AND 동전 상자(5만/6만) ALWAYS shows red "더 이상 사용할 수 없습니다" (cannot use more). Tested with auto-battle ON and OFF → same. long_press also fails. DO NOT retry more than once per session. Boxes present: 일괄 비급서 상자(귀속) x6 (row3col4 ~584,115), 동전 상자 x2-3 (row7col4 ~584,217). All stuck.
- Other bound: 소환권 x12, 강호의 증표 ~936, 강화석 9/10, 혼령석/영혼석/혼원/월석/활석 50+, gems (diamond 110, orbs 30-50), etc. in 기타 tab.

## PANELS / FEATURES (verified)
- **이벤트 (547,332):** left menu x≈55, y: 28일출석체크85 / 누적접속113 / 미르148 / 명성달성186 / 미션패스215.
  - **28일 출석체크: Day3 NOW CLAIMED (event 261) — reward animation fired, day3 shows 완.** Days1-3 all 완. Day4+ future.
  - 누적 접속: ALL tiers claimed (완).
  - 미르 이벤트: PASSIVE buff 동전 +100% & 명성경험치 +10% **18:00-22:00 daily**. Farm harder then.
  - 명성 달성: 100/200/400/600 claimed; 800 & 1000 locked (need 명성≥800; now ~690).
  - **미션패스 (7일 미션):** day1 tab active. Tasks: 접속1/1✓, 랭킹2000/2000✓, 일일업적3/3✓ (all 보상완료). 장비강화시도 0/30 (보상받기, NOT complete), 동전소모 307500/500000 (보상받기, NOT complete). **Days 2-6 tabs LOCKED/dimmed** (tapping 2일차 did nothing). 일괄 받기 (515,338). Nothing new to claim.
- **시즌패스 (582,332):** 소환 패스. 일괄 받기 (528,303) claims free pass rewards → arrives BY MAIL. Has red dot (unchecked this session).
- **아이템도감 (515,91):** tabs 장비/기타/비급서 수집. 일괄 등록 (415,338) → dialog → 등록 (400,258). 비급서 수집 일괄 등록 WORKS (→2.26%).
- **대장간/강화소 (555,91):** tabs 장비강화/다중강화/옵션변경/장비제련. 재료 tab 강화석 9/10 (need 10) + purple crystal 90. **Enhancement BLOCKED until 10th 강화석.**
- **상점 (478,22):** tabs 패키지 / 소환 / 교환소 / 제작 / 명예상점 (top, y≈48-52). **Tab navigation is UNRELIABLE — taps at 250/258/285 y48-52 did NOT switch tabs; content stayed on gold-exchange (교환소) buying gold with real-money W (USELESS). ABANDON shop navigation.** 소환 = gacha costing 120 gem (PROTECT). Do NOT spend 돈/gem.
- **무공 (584,22):** tabs top y≈22 (염원석/자체/무공/경지). Skill list = 7+ locked skills all "이적 습득하지 않은 무공입니다" (not learned): 호신강기, 심검, etc. Each needs a specific 비급서 book. Tapping a skill shows info tooltip (e.g. 호신강기: shield, 내공25, 방어력+10 for 300s) but NO learn button — must have the book. No learnable books available (boxes stuck). 8 empty quickslots at bottom.
- **설정 (615,332):** 자체/내공 회복제 ON.

## Currency classification
- **돈 ~4.64M tradable** — MAIN farm target, PROTECT (never spend). Growing from farm.
- **Blue gem 229 tradable** — PROTECT (do not gacha).
- **Bound growth (spend actively — BUT most sinks are BLOCKED this session):** 강호의 증표 ~936 (no working sink found), 강화석 9/10 (need 10th, no source found), 혼령석/영혼석/혼원/월석/활석 50+, 소환권 12, **비급서 상자 x6 + 동전 상자 (사용 BROKEN)**, chests, gems.

## Policy
1) Spend bound growth mats actively — but box 사용 & shop tabs are BROKEN, so pivot to farming; 2) Protect 돈/gem; 3) AFK farm + sweep ≤5 waits then clear red dots; 4) Solo/auto; 5) ≤3 tries then abandon; 6) NEVER Back/Escape in-game (tap X); 7) some reward buttons need long_press; 8) verify coords from CURRENT screenshot; 9) ignore 'aborted' notices; 10) farm hard 18:00-22:00 (미르 +100% 동전).
