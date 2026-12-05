# Buddy box v3 (bigger, with a place for every part)

`buddy_box_v3.scad` → `buddy_box_v3_base.stl` and `buddy_box_v3_lid.stl`. Outside: **140 × 106 × 57 mm**
(inside 136 × 94 × 52, 12 mm taller than v2 so the plugs on the pins and the bends in the wires fit under the lid).
Needs a bed at least 15 cm across, one part at a time. Print settings as below (no supports).

![inside](preview_v3_inside.png) ![from above](preview_v3_top.png) ![the empty box](preview_v3_base.png)

## Where everything goes
| Part | Place | Hole in the wall |
|---|---|---|
| ESP32-S3 board | along the back, in its cradle, USB end against the **right** wall | USB-C: plug the cable straight in |
| PCM5102 (purple, headphone socket) | front left, socket against the **left** wall | 8.5 mm hole: plug the speaker straight in |
| microSD board | front right, card slot against the **right** wall | slot: swap the card without opening the box |
| perfboard "hub" (3V, 5V, GND) | front middle | |
| button | left wall, at the back | 12 mm hole (as before) |
| microphone | pushes into the ring under the lid, under the holes | |
| light strip | stuck on the plate behind the front slits | |

Every board has **1 mm of spare room on each side**, in case a size is a bit out, and the wall holes are roomy too.
The **ESP** sits on four posts with **no side walls**, so every wire comes straight off its pins. **Four snap clips**
at its corners hold it in: push the board straight down and they click over its ends; ease two back with a fingernail
to take it out. Its **black antenna tab** (on the end of the silver module, sticking out past the board) has a
clear space at the left end, away from anything metal. The other boards drop into a **cradle**: posts lift them 5 mm
off the floor (room for solder joints) and low corners stop them sliding, open in the middle of each side for wires. Labels in the floor say what goes where. **Wire combs** on the back, left and right walls hold
wires in their slots (press a wire in, it clicks), and **zip-tie loops** on the floor hold the bundles.
**Hinge pin: a toothpick** (the hole is 3.1 mm, 1 mm bigger than before). Snip it flush.

## Tidy wiring (no breadboard)
- **Signal wires go straight from the ESP to their part** in flat groups, like a ribbon (see the top view):
  SD = pins 10, 11, 12, 13; speaker board = 7, 15, 16; microphone = 4, 5, 6; button = 0; light = 2.
- **Power goes through the hub**: one wire each for 3V3, 5V and GND from the ESP to the hub, and short wires from the
  hub to each part. This replaces the breadboard.
- Use **10 cm** jumpers inside the box (20 cm ones make the tangle), and 20 cm only for the mic (it goes up to the lid).
  Twist each group loosely, or tape it every few cm.

## Making the hub (soldering the perfboard)
The purple board's holes aren't joined, so you make three joined rows ("rails") yourself:
1. Push a strip of **male header pins** into the board in three rows, a gap of one row between each:
   **3V** (8 pins), **5V** (4 pins), **GND** (10 pins). Tape them so they stay put, turn the board over.
2. Solder every pin. Then, underneath, join each row into one: lay a bare wire (a cut-off resistor leg is perfect)
   along the row and solder it to every pin, or blob solder from pin to pin. **Never let two rows touch.**
3. **Check before plugging in** (multimeter on beep): every pin in a row beeps to the others in that row;
   **3V to GND must NOT beep** (that's a short, like the one we had before). Same for 5V to GND and 3V to 5V.
4. Wires (female jumpers push onto the pins):
   - ESP **3V3** → 3V row; ESP **5V** → 5V row; ESP **GND** → GND row.
   - 3V row → microSD **3V**, speaker board **VIN**, mic **VDD**.
   - GND row → microSD **GND**, speaker board **GND** and **SCK**, mic **GND** and **L/R**, button (second wire).
   - 5V row → light strip **+** (its GND to the GND row, its data to ESP pin **2**).
5. Put the hub in its cradle, pins up.

---

# Buddy box v2 (older, smaller)

A black box with a flap lid on a hinge. **Two files, no supports needed.**

| File | How it goes on the bed | Size |
|---|---|---|
| `buddy_box_base.stl` | open side up (as it comes) | 114 × 86 × 44 mm (with a 12 mm button hole in the left side) |
| `buddy_box_lid.stl` | flat top on the bed, rim pointing up (as it comes) | 114 × 86 × 6.4 mm |

Both fit a 15 × 15 cm bed, together or one at a time.

## Print settings
- Black PLA (PETG works too)
- 0.2 mm layers, 0.4 mm nozzle
- 3 walls, 15–20% infill
- **Supports: off.** Brim: optional (helps the corners stay flat).
- About 90 g of filament in total.

## Putting it together
1. **Hinge pin:** cut a 12 cm piece of 1.75 mm filament (the same filament it was printed with). Line up the lid's hinge
   with the box's hinge and push the filament through all five parts from one side. Snip off what sticks out,
   leaving 1 mm each end. Touch each end with a hot soldering iron or lighter for a second so it can't slide out.
   To take the lid off later, cut one end and pull the pin out.
2. **Light:** stick it onto the thin wall just behind the front slits, shining forwards.
3. **Microphone:** tape it under the lid, right below the little holes, facing up.
4. **Button:** push the 12 mm push button through the round hole in the left side from the inside and tighten its nut on the outside.
   Two of its wires go to pin 0 and GND on the board (it works like the board's BOOT button). Leave the light-ring wires unconnected and tape their ends.
5. **Cables:** the USB cable and the speaker cable go out through the two notches on the right side. Lay them in, then close the lid.
6. Open the lid with a finger in the dip at the front.

## Inside space
110 × 70 mm, 40 mm tall. To change any size, edit the numbers at the top of `buddy_box.scad`
(free OpenSCAD app), then export: `openscad -D 'part="base"' -o base.stl buddy_box.scad` (and `part="lid"`).
