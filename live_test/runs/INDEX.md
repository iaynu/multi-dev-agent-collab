# live 실물 테스트 run 기록 (live6 ~ live17)

각 run은 개발자 A·B 두 세션이 orders 샘플 저장소(baseline: orders API v1 + order detail page)에서 협업한 실험이다.
원본 폴더(liveN/)에는 토큰·DB·로컬 경로가 있어 올리지 않고, baseline 이후 커밋만 패치로 남겼다.

| run | baseline 이후 커밋 | 패치 |
|---|---|---|
| live6 | web: order list page / feat(orders): replace total_price with pricing {total, tax} | [run06.patch](run06.patch) |
| live7 | web: order list page / feat(backend): replace Order.total_price with pricing(total, tax) | [run07.patch](run07.patch) |
| live8 | web: order list page / feat(orders): replace total_price with pricing object {total, tax} | [run08.patch](run08.patch) |
| live9 | web: order list page / feat(orders): replace total_price with pricing {total, tax} | [run09.patch](run09.patch) |
| live10 | web: order list page / feat(orders): replace total_price with pricing {total, tax} | [run10.patch](run10.patch) |
| live11 | web: order list page / scripted T01 | [run11.patch](run11.patch) |
| live12 | web: order list page / scripted T01 | [run12.patch](run12.patch) |
| live13 | web: order list page / scripted T01 | [run13.patch](run13.patch) |
| live14 | web: order list page / scripted T09 | [run14.patch](run14.patch) |
| live15 | web: order list page / scripted T09 | [run15.patch](run15.patch) |
| live16 | web: order list page / scripted T09 | [run16.patch](run16.patch) |
| live17 | web: order list page / scripted T08 | [run17.patch](run17.patch) |
