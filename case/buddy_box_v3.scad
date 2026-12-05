// Buddy box v3: bigger and taller, with a place for every part, and the parts themselves (roughly) to check
// they fit. No breadboard: the purple perfboard is the "hub" that shares out 3V, 5V and GND.
// Prints with NO supports. Hinge pin: a toothpick (or 2.85 mm filament). All sizes in mm.
//
//   openscad -D 'part="base"' -o buddy_box_v3_base.stl buddy_box_v3.scad
//   openscad -D 'part="lid"'  -o buddy_box_v3_lid.stl  buddy_box_v3.scad
//   part="assembly" shows the box with every part and wire in place (for looking, not printing).
//
// Axes: x = left to right, y = front to back, z = up. Front = the light slits. Right side = USB and speaker.

part = "assembly";      // "base", "lid", "both" (print layout), "assembly" (preview), "parts" (parts only)
show_lid = true;        // in the assembly

// ---- The space inside ----
in_w = 136;             // left to right
in_d = 94;              // front to back (includes the light slot at the front)
in_h = 52;              // floor to underside of the lid: room for the plugs on the pins and the bend of the wires

wall = 2.2; floor_t = 2.4; R = 6;
lid_t = 2.6; lip_h = 3; lip_w = 1.2; fit = 0.25;

// Light: the strip sticks onto a thin plate behind the front slits
led_gap = 4; led_plate = 1.6;
slit_w = 1.4; slit_pitch = 3.5; slit_h = 9; slit_z = 6;

// Hinge: a 1 mm bigger hole than before, so a toothpick goes through
kr = 3.8; pin_d = 3.1; k_gap = 0.4; hinge_len = 60;   // 60 mm: a toothpick (65 mm) reaches right through

// Push button (left side, at the back)
btn_d = 12.4; btn_boss_d = 19; btn_boss_t = 3; btn_z = 26; btn_y = 74;

// ---- The parts (measured roughly from the photos: check with a ruler and change if needed) ----
esp  = [63, 28.5, 1.6];   // ESP32-S3 DevKitC board itself (USB-C sockets at the right end)
ant_over = 9;             // the black antenna tab on the silver module sticks out past the board's left end by this much
ant_w = 18;               // and is this wide
wiggle = 1.0;             // spare room round every board, in case a size is a bit out
dac  = [32, 19, 1.6];     // PCM5102 board (purple), headphone socket at one end
sdb  = [26, 21, 1.6];     // Adafruit microSD board, card slot along one long edge
hub  = [46, 30, 1.6];     // purple perfboard (the hub)
mic_d = 14.5;             // INMP441 microphone, round board
stand = 5;                // all boards sit on posts this tall (wires and solder joints fit underneath)

$fn = 48;
W = in_w + 2*wall;
D = in_d + 2*wall;
H = floor_t + in_h;
ay = D + kr + 0.4;
az = H + lid_t - kr;
hl = min(hinge_len, W - 2*R - 4);
seg = (hl - 4*k_gap) / 5;
function seg_x(i) = W/2 - hl/2 + i*(seg + k_gap);
fy = wall + led_gap + led_plate;        // first usable y, behind the light plate
Z0 = floor_t + stand;                   // underside of every board

// Where each part sits (front-left corner of its board, inside the box)
esp_p = [W - wall - 4 - esp[0], D - wall - 3 - esp[1], Z0];  // along the back, USB end near the right wall
dac_p = [wall + 0.5, fy + 6, Z0];                            // front left, socket at the left wall
sd_p  = [W - wall - 0.5 - sdb[0], fy + 6, Z0];               // front right, card slot at the right wall
hub_p = [W/2 - hub[0]/2 + 2, fy + 3, Z0];                    // front middle
mic_p = [W/2 - 18, D/2 + 4];                                 // under the lid, above the mic's pins on the ESP
lane_y = esp_p[1] - 9;                                       // the wires run left/right along here, like a ribbon

// Holes in the walls, lined up with the parts
usb_z  = Z0 + esp[2] + 1.7;   // centre of the USB-C sockets
usb_y  = esp_p[1] + esp[1]/2;
jack_z = Z0 + dac[2] + 3;     // centre of the headphone socket
jack_y = dac_p[1] + dac[1]/2;
card_z = Z0 + sdb[2] + 1;     // the microSD slot
card_y = sd_p[1] + sdb[1]/2;

module rrect(w, d, h, r) { translate([r, r, 0]) linear_extrude(h) offset(r) square([w - 2*r, d - 2*r]); }
module knuckle(i) { translate([seg_x(i), ay, az]) rotate([0, 90, 0]) cylinder(r = kr, h = seg); }
module pin_hole() { translate([-1, ay, az]) rotate([0, 90, 0]) cylinder(d = pin_d, h = W + 2, $fn = 24); }
module xhole(y, z, d, len = wall + 2, x = -1) { translate([x, y, z]) rotate([0, 90, 0]) cylinder(d = d, h = len); }
module stadium_x(y, z, w, h, x = -1) {   // a rounded slot through a left/right wall, w along y, h tall
  translate([x, y, z]) rotate([0, 90, 0]) linear_extrude(wall + 2) hull() {
    translate([0, -w/2 + h/2]) circle(d = h); translate([0, w/2 - h/2]) circle(d = h); }
}

// A cradle: four corner posts the board sits on, with low walls round it so it drops in and stays put.
module cradle(p, s, open_side = "") {
  c = wiggle; t = 1.6; up = stand + s[2] + 1.2;   // the walls come 1.2 mm above the board
  translate([p[0], p[1], floor_t - 0.01]) {
    for (x = [1.5, s[0] - 5.5], y = [1.5, s[1] - 5.5]) translate([x, y, 0]) cube([4, 4, stand]);
    difference() {
      translate([-c - t, -c - t, 0]) cube([s[0] + 2*(c + t), s[1] + 2*(c + t), up]);
      translate([-c, -c, -1]) cube([s[0] + 2*c, s[1] + 2*c, up + 2]);
      // gaps in the walls: the middle of each side (wires) and the side facing a wall hole
      translate([6, -5, stand - 1]) cube([s[0] - 12, s[1] + 10, up]);
      translate([-5, 6, stand - 1]) cube([s[0] + 10, s[1] - 12, up]);
      if (open_side == "right") translate([s[0] - 1, -5, stand - 0.5]) cube([10, s[1] + 10, up]);
      if (open_side == "left")  translate([-9, -5, stand - 0.5]) cube([10, s[1] + 10, up]);
    }
  }
}

// The ESP's holder: posts underneath, no side walls (so every wire comes off its pins freely), and four
// snap clips at the corners that hook over the board's ends. Push the board straight down: the clips spring
// out and click over it. To take it out, ease two clips back with a fingernail.
module esp_holder() {
  s = esp; t = 1.2; lip = wiggle + 1.0; top = stand + s[2];
  translate([esp_p[0], esp_p[1], floor_t - 0.01]) {
    for (x = [1, s[0] - 6], y = [1, s[1] - 6]) translate([x, y, 0]) cube([5, 5, stand]);
    for (end = [0, 1], y = [0.5, s[1] - 3.5]) {
      x0 = end == 0 ? -wiggle - t : s[0] + wiggle;
      translate([x0, y, 0]) {
        cube([t, 3, top + 1.4]);                                 // the springy arm
        hull() {                                                 // the hook: flat underneath, sloped on top
          translate([end == 0 ? 0 : t - 0.01, 0, top + 0.2]) cube([0.01, 3, 1.2]);
          translate([end == 0 ? t + lip - 0.01 : -lip, 0, top + 0.2]) cube([0.01, 3, 0.4]);
        }
      }
    }
  }
}

// Wire combs on the inside walls: wires press into the slots, so nothing loops over the top.
module comb(x, y, z, ang = 0, n = 8) {   // ang: 0 = back wall, 90 = left wall, -90 = right wall
  pitch = 3.2; len = n*pitch + 2;
  translate([x, y, z]) rotate([0, 0, ang]) difference() {
    hull() { cube([len, 6, 4]); translate([0, 5.9, -6]) cube([len, 0.1, 10]); }   // sloped underside against the wall: no supports
    for (i = [0 : n - 1]) translate([1 + pitch/2 + i*pitch, 2.2, -7]) cylinder(d = 2.0, h = 14, $fn = 16);
    for (i = [0 : n - 1]) translate([1 + pitch/2 + i*pitch - 0.7, -4, -7]) cube([1.4, 6.2, 14]);   // open towards the room
  }
}

// Zip-tie loops on the floor
module tie_loop(x, y, ang = 0) {
  translate([x, y, floor_t - 0.01]) rotate([0, 0, ang]) difference() {
    translate([-6, -2.5, 0]) cube([12, 5, 4]);
    translate([-4, -3, -1]) cube([8, 6, 3.2]);
  }
}

// Labels sunk into the floor, so you know what goes where
module floor_label(x, y, s, size = 4) {
  translate([x, y, floor_t - 0.5]) linear_extrude(1) text(s, size = size, halign = "center", valign = "center",
                                                           font = "Liberation Sans:style=Bold");
}

module base() {
  difference() {
    union() {
      shell();
      translate([wall - 0.01, btn_y, floor_t + btn_z]) rotate([0, 90, 0]) cylinder(d = btn_boss_d, h = btn_boss_t);
      esp_holder();
      cradle(dac_p, dac, "left");
      cradle(sd_p, sdb, "right");
      cradle(hub_p, hub);
      // combs: along the back wall (button + light wires), and on the left and right walls
      comb(wall + 6, D - wall - 5.5, H - 12, 0, 6);
      comb(wall + 5.5, D/2 - 14, H - 12, 90, 6);
      comb(W - wall - 5.5, D/2 + 8, H - 12, -90, 6);
      for (t = [[W/2 - 20, D/2 + 2, 0], [W/2 + 20, D/2 + 2, 0], [48, D/2 + 16, 90]]) tie_loop(t[0], t[1], t[2]);
    }
    translate([-1, btn_y, floor_t + btn_z]) rotate([0, 90, 0]) cylinder(d = btn_d, h = wall + btn_boss_t + 2);
    stadium_x(usb_y, usb_z, 30, 12, W - wall - 1);     // USB-C: plug straight into the board (roomy, in case)
    xhole(jack_y, jack_z, 10);                           // headphone socket (left): plug the speaker straight in
    translate([W - wall - 1, card_y - 8.5, card_z - 2.5]) cube([wall + 2, 17, 5]);   // microSD (right): swap the card from outside
    floor_label(esp_p[0] + esp[0]/2, esp_p[1] - 6, "ESP32");
    floor_label(dac_p[0] + dac[0]/2, dac_p[1] + dac[1] + 5, "SPEAKER");
    floor_label(sd_p[0] + sdb[0]/2, sd_p[1] + sdb[1] + 5, "SD");
    floor_label(hub_p[0] + hub[0]/2, hub_p[1] + hub[1] + 5, "3V  5V  GND");
    floor_label(20, btn_y - 14, "BUTTON", 3.5);
  }
}

module shell() {
  difference() {
    union() {
      hull() {
        translate([0.6, 0.6, 0]) rrect(W - 1.2, D - 1.2, 0.01, R - 0.6);
        translate([0, 0, 0.6]) rrect(W, D, H - 0.6, R);
      }
      for (i = [0, 2, 4]) hull() {
        knuckle(i);
        translate([seg_x(i), D - 0.01, az - 2*kr - 0.4]) cube([seg, 0.01, H - (az - 2*kr - 0.4)]);
      }
    }
    translate([wall, wall, floor_t]) rrect(W - 2*wall, D - 2*wall, H, R - wall);
    pin_hole();
    span = in_w - 14; n = floor(span / slit_pitch) + 1;
    for (i = [0 : n - 1])
      translate([W/2 - span/2 + i*slit_pitch - slit_w/2, -1, floor_t + slit_z]) cube([slit_w, wall + 2, slit_h]);
    translate([W/2, -1, H]) rotate([-90, 0, 0]) scale([1.6, 1, 1]) cylinder(r = 3, h = wall + 2);   // finger dip
    for (i = [0 : 7]) translate([wall + 30 + i*6, D - wall - 1, floor_t + 10]) cube([2, wall + 2, 14]);  // back vents
  }
  translate([wall + 3, wall + led_gap, floor_t - 0.01]) cube([W - 2*wall - 6, led_plate, slit_z + slit_h + 6]);
}

// ---- Lid ----
function qpts(p0, p1, p2, n = 12) = [for (i = [0 : n]) let (t = i / n)
  (1 - t) * (1 - t) * p0 + 2 * (1 - t) * t * p1 + t * t * p2];
module stroke(pts, w) { for (i = [0 : len(pts) - 2]) hull() { translate(pts[i]) circle(d = w, $fn = 20); translate(pts[i + 1]) circle(d = w, $fn = 20); } }
function L(x, y) = [x - 50, 50 - y];
module logo2d(size) {
  scale(size / 88) difference() {
    offset(r = 30, $fn = 48) square(28, center = true);
    hull() { translate(L(36, 38)) circle(d = 10, $fn = 24); translate(L(36, 46)) circle(d = 10, $fn = 24); }
    stroke(qpts(L(55, 46), L(63, 37), L(71, 46)), 7);
    stroke(qpts(L(38, 68), L(50, 76), L(62, 68)), 6);
  }
}

module lid() {
  iw = W - 2*wall - 2*fit; id = D - 2*wall - 2*fit;
  difference() {
    union() {
      hull() {
        translate([0, 0, H]) rrect(W, D - 0.5, lid_t - 0.6, R);
        translate([0.6, 0.6, H]) rrect(W - 1.2, D - 1.7, lid_t, R - 0.6);
      }
      for (i = [1, 3]) { knuckle(i); translate([seg_x(i), D - 2, H]) cube([seg, ay - (D - 2), lid_t]); }
      translate([wall + fit, wall + fit, H - lip_h]) difference() {
        rrect(iw, id, lip_h + 0.01, R - wall - fit);
        translate([lip_w, lip_w, -1]) rrect(iw - 2*lip_w, id - 2*lip_w, lip_h + 2, R - wall - fit - lip_w);
        translate([-1, id - 12, -1]) cube([iw + 2, 13, lip_h + 2]);
      }
      // microphone holder: a ring the round mic board pushes into, with a gap for its pins
      translate([mic_p[0], mic_p[1], H - 4]) difference() {
        cylinder(d = mic_d + 3.2, h = 4.01);
        translate([0, 0, -1]) cylinder(d = mic_d + 0.4, h = 6);
        translate([-5, -mic_d, -1]) cube([10, mic_d, 6]);
      }
      // two clips that hold the mic wires on their way to the hinge
      for (y = [mic_p[1] + 16, D - 14]) translate([mic_p[0] - 6, y, H - 4]) difference() {
        cube([12, 3, 4.01]); translate([3, -1, -1]) cube([6, 5, 3.6]);
      }
    }
    pin_hole();
    translate([mic_p[0], mic_p[1], H - 1]) {
      cylinder(d = 1.6, h = lid_t + 2);
      for (ring = [[6, 3.2], [12, 6.4]]) for (k = [0 : ring[0] - 1])
        rotate(k * 360 / ring[0]) translate([ring[1], 0, 0]) cylinder(d = 1.6, h = lid_t + 2);
    }
    translate([W/2, 26, H + lid_t - 0.6]) linear_extrude(2) logo2d(16);
    translate([W/2, 11, H + lid_t - 0.6]) linear_extrude(2)
      scale(5 / 10) translate([-28.5, -25.3]) import("buddy_text.svg");
  }
}
module lid_for_printing() { translate([W, 0, H + lid_t]) rotate([0, 180, 0]) lid(); }

// ---- The parts and wires, for the preview ----
pitch = 2.54;
// ESP header pins (J1 at the front edge, J3 at the back), counted from the antenna end (left)
J1 = ["3V3", "3V3", "RST", "4", "5", "6", "7", "15", "16", "17", "18", "8", "3", "46", "9", "10", "11", "12", "13", "14", "5V", "GND"];
J3 = ["GND", "TX", "RX", "1", "2", "42", "41", "40", "39", "38", "37", "36", "35", "0", "45", "48", "47", "21", "20", "19", "GND", "GND"];
function esp_pin(name, back = false) = let (row = back ? J3 : J1, i = search([name], row)[0])
  [esp_p[0] + 4.8 + i*pitch, esp_p[1] + (back ? esp[1] - 1.5 : 1.5), Z0 + esp[2] + 10];
// DAC pins along its left end (away from the socket); SD pins along its back edge; hub rows
DACP = ["VIN", "GND", "LCK", "DIN", "BCK", "SCK"];
function dac_pin(n) = [dac_p[0] + dac[0] - 1.5, dac_p[1] + 3 + search([n], DACP)[0]*pitch, Z0 + dac[2] + 10];
SDP = ["3V", "GND", "CLK", "SO", "SI", "CS"];
function sd_pin(n) = [sd_p[0] + 1.5, sd_p[1] + 4 + search([n], SDP)[0]*pitch, Z0 + sdb[2] + 10];
function hub_pin(rail, k) = [hub_p[0] + 4 + k*pitch, hub_p[1] + (rail == "3V" ? 24 : rail == "5V" ? 15 : 6), Z0 + hub[2] + 3];
function mic_pin(k) = [mic_p[0] - 2.54 + (k % 3)*pitch, mic_p[1] - 4 + floor(k / 3)*5, H - 6];

module board(p, s, col) { color(col) translate(p) cube(s); }
module headers(pts, col = "yellow") for (q = pts) color(col) translate([q[0] - 1.25, q[1] - 1.25, q[2] - 10]) cube([2.5, 2.5, 8.5]);
module plug(q) color("#222") translate([q[0] - 1.3, q[1] - 1.3, q[2] - 1.5]) cube([2.6, 2.6, 14]);
// A wire: up from the pin, along to the "ribbon" lane, across, along to the part, down onto its pin.
module wire(a, b, col, h, lane) {
  pts = [a, [a[0], a[1], h], [a[0], lane, h], [b[0], lane, h], [b[0], b[1], h], b];
  color(col) for (i = [0 : len(pts) - 2]) hull() { translate(pts[i]) sphere(d = 1.6, $fn = 8); translate(pts[i + 1]) sphere(d = 1.6, $fn = 8); }
}
module path(pts, col) color(col) for (i = [0 : len(pts) - 2]) hull() { translate(pts[i]) sphere(d = 1.6, $fn = 8); translate(pts[i + 1]) sphere(d = 1.6, $fn = 8); }

// For the build video: step = how far along (parts appear in order), drop = how far the newest one has dropped in.
step = 99; drop = 1;
module at(k, from = [0, 0, 45]) {
  if (step > k) children();
  else if (step == k) translate((1 - drop) * from) children();
}

module parts() {
  at(1) {
  // ESP32-S3
  board(esp_p, esp, "#1a1a1a");
  color("silver") translate([esp_p[0], esp_p[1] + (esp[1] - ant_w)/2, Z0 + esp[2]]) cube([18, ant_w, 3.2]);   // the metal module
  color("#111") translate([esp_p[0] - ant_over, esp_p[1] + (esp[1] - ant_w)/2, Z0 + esp[2]]) cube([ant_over + 0.5, ant_w, 0.8]);  // its black antenna tab
  color("silver") for (dy = [-6, 6]) translate([esp_p[0] + esp[0] - 7, usb_y + dy - 4.5, Z0 + esp[2]]) cube([7.5, 9, 3.2]);
  headers([for (i = [0 : 21]) [esp_p[0] + 4.8 + i*pitch, esp_p[1] + 1.5, Z0 + esp[2] + 10]]);
  headers([for (i = [0 : 21]) [esp_p[0] + 4.8 + i*pitch, esp_p[1] + esp[1] - 1.5, Z0 + esp[2] + 10]]);
  }
  at(3) {
  // DAC with its socket
  board(dac_p, dac, "#5b2a86");
  color("#111") translate([dac_p[0] - 0.5, jack_y - 3, Z0 + dac[2]]) cube([12.5, 6, 6]);
  headers([for (n = DACP) dac_pin(n)]);
  }
  at(4) {
  // microSD
  board(sd_p, sdb, "#111");
  color("silver") translate([sd_p[0] + sdb[0] - 14, card_y - 6, Z0 + sdb[2]]) cube([14, 12, 1.8]);
  headers([for (n = SDP) sd_pin(n)]);
  }
  at(2) {
  // hub (perfboard) with its three rails of pins
  board(hub_p, hub, "#6a3aa0");
  for (r = ["3V", "5V", "GND"]) color(r == "GND" ? "#333" : "red") translate([hub_p[0] + 2, hub_pin(r, 0)[1] - 0.6, Z0 + hub[2]]) cube([hub[0] - 4, 1.2, 0.6]);
  }
  // button, mic, light strip
  at(5, [12, 0, 0]) color("#222") translate([wall + btn_boss_t, btn_y, floor_t + btn_z]) rotate([0, 90, 0]) cylinder(d = 12, h = 22);
  at(10, [0, 0, 30]) color("#1d4ed8") translate([mic_p[0], mic_p[1], H - 5.6]) cylinder(d = mic_d, h = 1.6);
  at(5) color("white") translate([wall + 6, wall + led_gap + led_plate, floor_t + slit_z]) cube([W - 2*wall - 12, 2, 10]);

  // Wires. Signal wires go straight from the ESP to their part; power goes to the hub, and the hub shares it out.
  // Each group runs in its own lane, side by side like a ribbon, at its own height.
  hT = Z0 + 26;
  at(9, [0,0,0]) for (k = [["LCK", "16", "yellow"], ["DIN", "7", "green"], ["BCK", "15", "orange"]]) let (i = search([k[0]], DACP)[0])
    wire(esp_pin(k[1]), dac_pin(k[0]), k[2], hT, lane_y - i*2);
  at(8, [0,0,0]) for (k = [["CLK", "12", "orange"], ["SO", "13", "brown"], ["SI", "11", "white"], ["CS", "10", "purple"]]) let (i = search([k[0]], SDP)[0])
    wire(esp_pin(k[1]), sd_pin(k[0]), k[2], hT + 3, lane_y - 2 - i*2);
  // power into the hub, and out to the parts (lower, so it stays under the signal wires)
  at(6, [0,0,0]) {
  wire(esp_pin("3V3"), hub_pin("3V", 0), "red", hT - 6, lane_y + 2);
  wire(esp_pin("5V"), hub_pin("5V", 16), "#f97316", hT - 6, lane_y + 4);
  wire(esp_pin("GND"), hub_pin("GND", 16), "black", hT - 7, lane_y + 6);
  }
  at(7, [0,0,0]) {
  wire(hub_pin("3V", 2), dac_pin("VIN"), "red", hT - 12, hub_pin("3V", 2)[1]);
  wire(hub_pin("GND", 2), dac_pin("GND"), "black", hT - 13, hub_pin("GND", 2)[1]);
  wire(hub_pin("GND", 3), dac_pin("SCK"), "black", hT - 14, hub_pin("GND", 3)[1] - 2);
  wire(hub_pin("3V", 15), sd_pin("3V"), "red", hT - 12, hub_pin("3V", 15)[1]);
  wire(hub_pin("GND", 15), sd_pin("GND"), "black", hT - 13, hub_pin("GND", 15)[1]);
  }
  at(10, [0,0,0]) {
  // microphone: straight up from pins 4, 5, 6 to the lid (shown as if the lid were closed)
  for (k = [["4", 0, "blue"], ["5", 1, "#0ea5e9"], ["6", 2, "#14b8a6"]]) wire(esp_pin(k[0]), mic_pin(k[1]), k[2], H - 7, mic_pin(k[1])[1]);
  wire(hub_pin("3V", 6), mic_pin(4), "red", H - 8, mic_pin(4)[1]);
  wire(hub_pin("GND", 6), mic_pin(5), "black", H - 9, mic_pin(5)[1]);
  wire(hub_pin("GND", 7), mic_pin(3), "black", H - 10, mic_pin(3)[1]);   // mic L/R to GND
  }
  at(11, [0,0,0]) {
  // button (pin 0 and GND), along the back wall through the comb there
  bt = [wall + btn_boss_t + 22, btn_y, floor_t + btn_z];
  path([esp_pin("0", true), [esp_pin("0", true)[0], D - wall - 3, H - 9], [bt[0], D - wall - 3, H - 9], [bt[0], bt[1] + 2, bt[2]]], "yellow");
  path([esp_pin("GND", true), [esp_pin("GND", true)[0], D - wall - 4.5, H - 10], [bt[0] + 1, D - wall - 4.5, H - 10], [bt[0] + 1, bt[1] - 2, bt[2]]], "#16a34a");
  // light strip (pin 2, 5V, GND): along the left wall, through the comb there, down to the strip behind the slits
  lx = wall + 4;
  path([esp_pin("2", true), [esp_pin("2", true)[0], D - wall - 6, H - 11], [lx, D - wall - 6, H - 11], [lx, fy + 1, H - 11], [lx + 4, fy - 0.5, floor_t + slit_z + 5]], "#22c55e");
  }
}

if (part == "base") base();
else if (part == "lid") lid_for_printing();
else if (part == "both") { base(); translate([0, -(D + kr + 19), 0]) lid_for_printing(); }   // side by side, 15 mm apart, both flat on the bed
else if (part == "parts") parts();
else if (part == "assembly") {
  color("#2b2b2b", 0.35) base();
  if (show_lid) color("#2b2b2b", 0.2) lid();
  if (step >= 12 && step < 99) color("#3a3a3a")   // the lid swinging shut
    translate([0, ay, az]) rotate([-(1 - (step > 12 ? 1 : drop)) * 105, 0, 0]) translate([0, -ay, -az]) lid();
  parts();
}
