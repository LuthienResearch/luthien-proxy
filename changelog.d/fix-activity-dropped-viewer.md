---
category: Fixes
---

**Activity monitor (no Redis) reconnects after falling behind**: when a viewer's 1000-event buffer fills, the in-process publisher now delivers what was already buffered and then ends that viewer's stream, so the page reconnects and shows new activity again. Before, the stream stayed open with only heartbeats, and the page looked connected while showing nothing new.
