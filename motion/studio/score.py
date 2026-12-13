"""Original 120 BPM, five-bar cue. No samples or external Python packages."""
import math
import random
import sys
import wave
from array import array

rate = 48000
tau = math.tau
rng = random.Random(77)
track = [[0.0] * (10 * rate) for _ in range(2)]


def note(start, pitch, duration, volume, pan=0, kind="bell"):
    hz = 440 * 2 ** ((pitch - 69) / 12)
    noise = 0.0
    for i in range(int(duration * rate)):
        t = i / rate
        p = t / duration
        phase = tau * hz * t
        amp = volume * min(1, i / 130) * (1 - p) ** 2
        if kind == "kick":
            s = math.sin(tau * (48*t + 3.9*(1-math.exp(-42*t))))
        elif kind == "bass":
            s = math.sin(phase + .38*math.sin(phase))
        elif kind in ("hat", "snap", "sweep"):
            raw = rng.uniform(-1, 1)
            noise += (raw - noise) * (.02 + .4*p*p)
            s = raw - noise
            if kind == "sweep":
                amp = volume * math.sin(math.pi*p)**3
                s = noise + .08*math.sin(phase*(1+2*p))
            elif kind == "snap":
                s = .58*s + .38*math.sin(phase)*math.exp(-55*t)
        elif kind == "pad":
            amp *= min(1,t*16)
            s = math.sin(phase) + .38*math.sin(phase*1.008)
        else:
            s = math.sin(phase + math.exp(-12*t)*.85*math.sin(phase*2))
        j = (round(start*rate)+i) % (10*rate)
        track[0][j] += amp*s*(1-pan)
        track[1][j] += amp*s*(1+pan)


for bar, chord in enumerate([[50,57,61,64], [47,54,57,62], [43,50,54,59],
                             [45,52,59,61], [50,57,61,66]]):
    start = bar*2
    for k, n in enumerate(chord):
        note(start+.018*k,n+12,1.98,.065,(k-1.5)*.25,"pad")
    for beat in range(4):
        t = start + beat*.5
        if (bar == 0 and beat < 2) or (bar == 3 and beat == 3) or t >= 9.5:
            continue
        note(t, 0, .34, .66, 0, "kick")
        note(t+.055, chord[0]-12, .45, .38, 0, "bass")
        note(t+.25,0,.087,.094,.32,"hat")
        if beat%2:
            note(t,73,.155,.26,-.13,"snap")
        note(t+.25,chord[(beat+1)%4]+12,.25,.096,(-1)**beat*.3)
        if beat in (1,3):
            note(t+.375,chord[1]+12,.19,.061,-.3)
for t in (.39, 3.08, 4.48, 5.75, 7.68, 8.25, 9.36):
    note(t,46,.49,.34,0,"sweep")
for t, n in [(.29,81),(.39,86),(1,74),(1.25,81),(1.5,78),
             (3.75,81),(3.83,86),(5.0,83),(6,76),(6.125,81),
             (7.5,90),(7.62,93),(8,78),(8.75,74),(9,81),(9.25,86)]:
    note(t,n,.62,.205)
    note(t+.1875,n,.45,.047,.54)
note(7.5,68,.077,.44,0,"snap")
out = array("h")
for i,(l,r) in enumerate(zip(*track)):
    for value in (l,r):
        out.append(round(30100*math.tanh(1.68*value)))
if sys.byteorder != "little":
    out.byteswap()
with wave.open(sys.argv[1],"wb") as file:
    file.setparams((2,2,rate,0,"NONE",""))
    file.writeframes(out.tobytes())
