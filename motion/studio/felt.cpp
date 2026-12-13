// LEO's deterministic CPU groom. Coordinates: y down, z towards the lens.
// Usage: felt first last resolution directory [workers]. Only active shots
// render.
#include <algorithm>
#include <atomic>
#include <cmath>
#include <cstdio>
#include <cstdlib>
#include <random>
#include <string>
#include <thread>
#include <vector>
using namespace std;
struct V {
  float x, y, z;
  V operator+(V b) const { return {x + b.x, y + b.y, z + b.z}; }
  V operator-(V b) const { return {x - b.x, y - b.y, z - b.z}; }
  V operator*(float a) const { return {x * a, y * a, z * a}; }
  float dot(V b) const { return x * b.x + y * b.y + z * b.z; }
  V unit() const { return *this * (1 / sqrtf(dot(*this) + 1e-12f)); }
  V turn(float a) const {
    return {x * cosf(a) - y * sinf(a), x * sinf(a) + y * cosf(a), z};
  }
  V yaw(float a) const {
    return {x * cosf(a) + z * sinf(a), y, z * cosf(a) - x * sinf(a)};
  }
};
float sat(float t) { return clamp(t, 0.f, 1.f); }
float ease(float t) {
  t = sat(t);
  return t * t * (3 - 2 * t);
}
float ramp(float a, float b, float t) { return ease((t - a) / (b - a)); }
struct RGB {
  unsigned char r, g, b;
};
unsigned char channel(float x) { return (unsigned char)clamp(x, 0.f, 255.f); }
struct Shot {
  int w;
  vector<float> depth;
  vector<RGB> pixels;
  mt19937 gen;
  float scale, cx, cy, tilt, pan, lift;
  float rand01() { return float(gen()) / 4294967296.f; }
  Shot(int n) : w(n), depth(n * n, -20), pixels(n * n) {}
  V camera(V a, bool head) {
    if (head)
      a = a.yaw(pan).turn(tilt) + V{0, lift, 0};
    float k = scale * 7 / (7 - a.z);
    return {cx + a.x * k, cy + a.y * k, a.z};
  }
  void dot(V p, RGB c) {
    int x = int(p.x), y = int(p.y);
    if (unsigned(x) >= unsigned(w) || unsigned(y) >= unsigned(w))
      return;
    int j = y * w + x;
    if (p.z > depth[j]) {
      depth[j] = p.z;
      pixels[j] = c;
    }
  }
  void triangle(V a, V b, V c, RGB color) {
    V u = b - a, v = c - a;
    float det = u.x * v.y - u.y * v.x;
    if (abs(det) < .0001f)
      return;
    int xmax = min(w - 1, int(max({a.x, b.x, c.x}))),
        ymax = min(w - 1, int(max({a.y, b.y, c.y})));
    for (int y = max(0, int(min({a.y, b.y, c.y}))); y <= ymax; ++y)
      for (int x = max(0, int(min({a.x, b.x, c.x}))); x <= xmax; ++x) {
        float dx = x + .5f - a.x, dy = y + .5f - a.y;
        float i = (dx * v.y - dy * v.x) / det, j = (dy * u.x - dx * u.y) / det;
        if (i >= 0 && j >= 0 && i + j <= 1)
          dot({float(x), float(y), a.z + i * u.z + j * v.z}, color);
      }
  }
  // Root positions and curls are in local coordinates. Reset each seed per limb
  // so no strand jumps between frames when a different part is occluded.
  void felt(int seed, V center, V radius, V color, int count, float length,
            float roll = 0, bool head = true, float occlusion = 0) {
    gen.seed(seed);
    // Solid felt core prevents the background showing through sparse flyaways.
    int cuts = radius.x > .2f ? 56 : 14;
    auto point = [&](int x, int y) {
      float a = 6.283185f * x / cuts, b = 2.1f * y / cuts;
      return camera(center + V{radius.x * cosf(a) * sinf(b),
                               radius.y * sinf(a) * sinf(b), radius.z * cosf(b)}
                                 .turn(roll),
                    head);
    };
    V base = color * .82f;
    RGB rgb0 = {channel(base.x), channel(base.y), channel(base.z)};
    for (int y = 0; y < cuts; y++)
      for (int x = 0; x < cuts; x++) {
        V p = point(x, y), q = point(x + 1, y), r = point(x + 1, y + 1),
          s = point(x, y + 1);
        triangle(p, q, r, rgb0);
        triangle(p, r, s, rgb0);
      }
    for (int i = 0; i < count; ++i) {
      float z = rand01() * 1.35f - .35f, a = rand01() * 6.283185f,
            r = sqrtf(1 - z * z);
      V d = {r * cosf(a), r * sinf(a), z};
      V n = V{d.x / radius.x, d.y / radius.y, d.z / radius.z}.unit().turn(roll);
      V p = center + V{radius.x * d.x, radius.y * d.y, radius.z * z}.turn(roll);
      V root = camera(p, head);
      float curl = rand01() * 6.28f, freq = 3 + rand01() * 7;
      float len = length * (.42f + rand01() * .9f);
      if (i % 17 == 0)
        len *= 1.92f;
      float shade = .76f + rand01() * .4f;
      if (root.x < -w * .14f || root.x > w * 1.14f || root.y < -w * .14f ||
          root.y > w * 1.14f)
        continue;
      V normal = head ? n.yaw(pan).turn(tilt) : n;
      if (normal.z < -.23f)
        continue;
      float key = sat(normal.dot({-.48f, -.74f, .47f}));
      float rim = powf(sat(1 - normal.z), 3) * sat(.65f - .6f * normal.y);
      float fill = sat(normal.dot({.85f, -.38f, .32f}));
      float light = .62f + .45f * key + .16f * fill + .10f * normal.z;
      if (occlusion > 0)
        light *= 1 - occlusion *
                         expf(-7 * (p.x * p.x + (p.y - .79f) * (p.y - .79f)));
      if (seed == 22)
        light *=
            1 -
            .59f * expf(-19 * (powf(abs(p.x) - .5f, 2) + powf(p.z - .83f, 2)));
      if (seed == 1)
        light *= 1 - .27f * ramp(.62f, .95f, abs(p.x)) * (1 - sat(p.y + .1f));
      V col =
          (color * light + V{85, 58, 38} * rim + V{16, 9, 3} * fill) * shade;
      V tangent = V{n.z, 0, -n.x}.unit(),
        bit = {-n.x * n.y, n.x * n.x + n.z * n.z, -n.y * n.z};
      V prev = root;
      for (int j = 0; j <= 6; ++j) {
        float t = j / 6.f, phase = curl + freq * t;
        V strand = n * (.44f * t - .13f) + tangent * (.32f * sinf(phase)) +
                   bit * (.32f * cosf(phase) + .22f * t);
        V q = camera(p + strand * len, head);
        float intensity = .81f + .25f * t + .08f * sinf(phase);
        V v = col * intensity;
        RGB rgb = {channel(v.x), channel(v.y), channel(v.z)};
        float dx = q.x - prev.x, dy = q.y - prev.y;
        int steps = 1 + int(max(abs(dx), abs(dy)));
        for (int k = 1; k <= steps; ++k) {
          V pos = prev + (q - prev) * (float(k) / steps);
          dot(pos, rgb);
          if (j <= 4 || scale > w * .6f) {
            dot(pos + V{1, 0, 0}, rgb);
            dot(pos + V{0, 1, 0}, rgb);
            dot(pos + V{1, 1, 0}, rgb);
          }
        }
        prev = q;
      }
    }
  }
  void paint(int f) {
    float t = f >= 245 ? f - 300 : f;
    float pull = ramp(17, 51, t) + 1 - ramp(-19, -1, t), close = 1 - pull;
    float fly = ramp(94, 107, t), back = ramp(-53, -36, t);
    float wink = ramp(6, 10, t) * (1 - ramp(17, 22, t));
    scale = w * (.263f + .78f * close + .008f * cosf(t * .11f) * pull);
    cx = w * (.5f - .39f * close - 1.3f * fly + 1.25f * (1 - back));
    cy = w * (.66f - .015f * close + .021f * sinf(pull * 6.28f));
    tilt = -.08f - .135f * wink + .10f * sinf(t * .071f);
    pan = .095f * sinf(t * .06283f) + .12f * ramp(75, 94, t);
    lift = -.075f * sinf(pull * 3.14159f) - .024f * sinf(t * .126f);
    const V purple = {206, 130, 252}, ear = {177, 98, 232}, ink = {22, 12, 32},
            peach = {255, 174, 131};
    float lag = .18f * sinf(6.28f * ramp(19, 56, t)) + .12f * wink;
    felt(1, {0, 0, 0}, {1, .87, .81}, purple, 105000, .066);
    felt(2, {-.85, -.64f - lag, .06}, {.61, .268, .305}, ear, 26000, .064,
         -.66f + lag);
    felt(3, {1, -.07f - lag * .65f, .03}, {.31, .64, .32}, ear, 30000, .063,
         -.46f - lag);
    for (int side : {-1, 1}) {
      float s = float(side), shut = side == 1 ? wink : 0;
      felt(4 + side, {.337f * s, -.09, .77},
           {.080f, .148f - .132f * shut, .077f}, ink, 5200, .019);
      if (shut < .85f)
        felt(11 + side, {.337f * s - .019f, -.14f + .04f * shut, .846},
             {.017f, .022f * (1 - shut), .009f}, {250, 220, 255}, 120, .004);
      for (int j = 0; j < 16; ++j) {
        float u = j / 15.f;
        felt(
            45 + j,
            {s * u * .187f, .212f + .078f * sinf(u * 3.14f), .787f - .033f * u},
            {.025, .025, .036}, ink, 120, .008);
      }
    }
    felt(9, {0, .15, .828}, {.115, .072, .064}, ink, 2100, .018);
    felt(10, {0, .203, .814}, {.024, .065, .026}, ink, 700, .009);
    felt(22, {0, 1.91f, .22}, {2.56f, 1.22f, .99f}, peach, 265000, .054, 0,
         false, .32);
    for (int side : {-1, 1}) {
      float s = float(side);
      felt(27 + side, {1.64f * s, 1.38f, -.53}, {1.22, .94, .9}, peach, 115000,
           .055, .21f * s, false);
      felt(35 + side, {s * .507f, .701f, .815}, {.255, .206, .22}, purple,
           14000, .05, .16f * s, false);
    }
  }
};
int main(int argc, char **argv) {
  if (argc < 5)
    return 1;
  atomic<int> next{atoi(argv[1])};
  int last = atoi(argv[2]), size = atoi(argv[3]);
  vector<thread> pool;
  for (int i = 0; i < (argc > 5 ? atoi(argv[5]) : 3); ++i)
    pool.emplace_back([&] {
      for (int f; (f = next++) <= last;) {
        if (f > 106 && f < 247)
          continue;
        Shot shot(size);
        shot.paint(f);
        string path = string(argv[4]) + "/" + to_string(f) + ".ppm";
        FILE *file = fopen(path.c_str(), "wb");
        if (!file)
          exit(2);
        fprintf(file, "P6\n%d %d\n255\n", size, size);
        if (fwrite(shot.pixels.data(), sizeof(RGB), size * size, file) !=
            size_t(size * size))
          exit(3);
        fclose(file);
      }
    });
  for (auto &thread : pool)
    thread.join();
}
