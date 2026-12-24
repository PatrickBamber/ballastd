# Recording a demo

`ballast demo` runs made-up machines for a screen recording of the tray and the web GUI. It
starts no programs and measures nothing: the names and sizes are invented. It cannot reach
your real daemon or its workloads. It has a port of its own (17433, on this machine only), a
temporary state directory that is deleted at the end, no tokens, and it reads no
configuration. It works on Linux, macOS and Windows. Open `http://127.0.0.1:17433/ui`.

With the extra `ballastd[links]` the demo is linked to two more made-up machines, a "Studio
workstation" and a "Travel laptop". They run in the same process and are gone with it. Without
the extra it shows its own machine only. It uses no tokens, so it cannot pair further ones: for
that use two daemons with the `fake` driver, as in the
[verification runbook](verify-ballastd.md#9-linked-machines-and-sign-in).

| Pool | Size | From the start | To add |
| --- | --- | --- | --- |
| `vram` | 24 GiB | `llama-3.1-8b` 10, `whisper-large-v3` 3 | `flux-schnell` 9, `gemma-3-12b` 9, `qwen3-32b` 20 |
| `ram` | 64 GiB | `document-index` 8, and 1 to 2 for each model | 2 to 6 for each model |

## Before you record

1. Install the tray ([SETUP.md](SETUP.md#5-add-a-tray-icon)). If a tray for your real daemon
   is running, quit it, as its menu shows your real workloads.
2. In a new terminal, so that no setting or token of a real daemon is around, run
   `unset BALLAST_URL BALLAST_UDS BALLAST_TOKEN BALLASTD_TOKEN BALLASTD_READ_TOKEN BALLASTD_MUTATE_TOKEN`
   (not needed on Windows if you never set them), then:

   ```sh
   ballast demo
   ```

3. In a second one, prepared in the same way:

   ```sh
   ballast tray --url http://127.0.0.1:17433
   ```

4. Open the web GUI from the tray, in a browser window without bookmarks, other tabs or a
   signed-in profile picture.
5. Record the tray and that window only, not a terminal: its prompt and title often show your
   user and computer name. If you need one, first run `PS1='$ '; clear`. Turn on "do not
   disturb", and hide desktop icons and other tray icons.

"About & settings" in the GUI shows the ballastd version and the kind of system it runs on, such as
`Linux 6.8.0 (x86_64)`. The tokens per second of `llama-3.1-8b` are invented, too, and CPU and
network are not shown. Neither it nor the tray shows a computer name, user name, path, token or any
address but `127.0.0.1`.

A browser that opens the page for the first time gets the introduction: five short pictures. It
makes a good opening. Show it again with **Settings > Show the introduction**.

## What to show

| | Do | See |
| --- | --- | --- |
| 1 | Open the tray menu | **Green.** Headroom of two pools, three workloads, the largest model |
| 2 | Open "Workloads" and "Leases" | Who holds what |
| 3 | "Open dashboard" | The same in the browser: cards, and a graph in which `document-index` depends on `llama-3.1-8b`. Click a card for its details |
| 4 | In the browser, "Start workload" on `flux-schnell` | **Amber**: about 6% of `vram` left. The icon follows within 5 seconds |
| 5 | In the tray, `flux-schnell`, "Evict…", then Cancel | Nothing happens without a confirmation |
| 6 | The same, and confirm | Green again. Its card says "Evicted" |
| 7 | In the browser, "Start workload" on `qwen3-32b` | It lists what has to stop first, and that `document-index` uses one of them. Confirm: amber, and a new largest model |
| 8 | In the tray, `qwen3-32b`, "Stop…", and confirm | Its lease is released. Green |
| 9 | "Drain everything…", and confirm | No workloads, all memory free |
| 10 | Start the demo again. Click a part of the memory bar, such as "KV cache" | Its details in a drawer |
| 11 | "Start workload" on `gemma-3-12b`, then Cancel | The warning that vLLM may stop at its start |
| 12 | "Optimise" | The advice to make the KV cache of `llama-3.1-8b` smaller |
| 13 | "All", then a machine on the map | Three linked machines, how they are connected, and the details of one |
| 14 | "Start workload" on `qwen3-32b` | "Where should it run?": this machine or the workstation |
| 15 | Press Ctrl+C in the terminal of `ballast demo` | **Red**: the daemon is not reachable |
| 16 | Run `ballast demo` again | Green, as at the start |

To start over at any time, do steps 15 and 16. At the end quit the tray and press Ctrl+C.
