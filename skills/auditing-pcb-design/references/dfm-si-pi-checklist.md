# 4-Layer PCB DFM, DFA, SI/PI & Layout Reference Checklist

Authoritative engineering thresholds compiled from JLCPCB 4-layer capabilities, IPC-2152, TI Buck/Driver app notes, ST AN4488/AN5406, and 4-layer SI/PI/EMC checklists.

## 1. JLCPCB 4-Layer Manufacturing Limits
* **Min Trace Width / Clearance**: `0.09–0.10 mm` (`3.5–4 mil`) hard floor; `0.127 mm` (`5 mil`) recommended default.
* **Min Mechanical Via Drill**: `0.20 mm` hard floor (`0.30 mm` preferred).
* **Min Annular Ring**: `0.15 mm` (`6 mil`) outer/inner (`(via_size - via_drill) / 2 >= 0.15 mm`).
* **Min Solder Mask Dam (Bridge)**: `0.10 mm` (`4 mil`) between pads.
* **Silkscreen**: Standard `>= 1.0 mm` height / `>= 0.15 mm` stroke; High-precision `>= 0.80 mm` height / `>= 0.10 mm` stroke.

## 2. Power, Thermal & Polygon Rules (IPC-2152 & TI Guidelines)
* **IPC-2152 External 1 oz Cu @ 2 A (`ΔT = 10 °C`)**: `0.25–0.30 mm` minimum; target `0.50–0.60 mm` traces or **local `F.Cu` copper polygons** for lower IR drop and inductance.
* **Buck Converter (`TPS561208`)**:
  * Use tight local copper polygons for `VIN` decoupling loop (`C_IN` → IC) to minimize $L \frac{di}{dt}$ overshoot.
  * Keep `SW` node (`U5.SW` → `L1`) as a **compact** local polygon — wide enough for current, never oversized (prevents EMI antenna).
  * Route `FB` as a thin trace away from `SW` and inductors.
* **Motor Driver (`DRV8871`)**: Exposed thermal pad with via array + bulk `VM` cap close to IC + broad copper pours/wide traces on `VM`/`OUT1`/`OUT2`.

## 3. STM32 & 4-Layer SI/PI/EMC (AN4488 / AN5406)
* **Stackup**: `F.Cu` (Sig+Pwr) / `In1.Cu` (**Solid GND**) / `In2.Cu` (Power planes) / `B.Cu` (Sig+stitched GND pour).
* **Decoupling & `VCAP`**: `100 nF` X7R/X5R at every `VDD` pin; `2.2–4.7 µF` low-ESR ceramic directly on `VCAP`; `100 nF` + `10 kΩ` pull-up on `NRST`; `BOOT0` pulled down to `GND` (never cap-coupled to `3.3 V`).
* **USB 2.0 & ESD**: Route `DP`/`DN` as a `90 Ω` diff pair; place ESD (`ESD122`/`USBLC6`) **closer to the USB connector than the MCU** (`dist(J, ESD) < dist(J, MCU)`).
* **Return Paths & Stitching**: High-speed vias (`F.Cu ↔ B.Cu`) need a `GND` return via within `<= 3.0 mm`; stitch perimeter `GND` pours to `In1.Cu`.

## 4. DFM / DFA Checks
* **Acid Traps**: Avoid acute trace-to-trace angles (`1° <= θ < 85°`).
* **Octilinear Routing**: Keep segments `>= 0.5 mm` aligned to `0° / 45° / 90° / 135°`.
* **Via-in-Pad**: Avoid vias inside SMD pads unless IPC-4761 Type VII (filled + capped + plated) is specified.
* **Tombstoning (`0402`/`0603`)**: Avoid `>= 3×` trace-width asymmetry between Pad 1 and Pad 2.
* **Teardrops & Copper Balance**: Enable teardrops on pads/vias and keep `B.Cu` copper balanced (`>= 5%`, `|F.Cu% - B.Cu%| <= 25%`) via a stitched `B.Cu` `GND` pour.
