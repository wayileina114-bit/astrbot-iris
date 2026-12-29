// Coordinates are anchored to the painted sill in the original 16:9 scene.
const body = new Path2D('M-48 0 Q-63 -7 -59 -31 C-55 -60 -34 -67 -31 -94 L-32 -112 L8 -114 C6 -86 22 -70 17 -47 L12 -9 Q25 -8 25 -1 Q23 4 14 3 L-8 2 Q-33 6 -48 0');
const head = new Path2D('M-28 -88 Q-42 -97 -40 -112 L-44 -115 L-38 -115 Q-37 -131 -28 -134 Q-9 -144 5 -133 Q15 -130 17 -118 L24 -114 Q24 -108 19 -106 Q17 -98 9 -98 L6 -88 Q-12 -79 -28 -88');
const ear = new Path2D('M-36 -122 Q-42 -137 -38 -157 Q-29 -153 -17 -134 L-12 -126');
const sleeping = new Path2D('M-75 -4 C-87 -34 -57 -60 -20 -57 C9 -57 30 -48 42 -32 C66 -11 39 3 14 4 L-54 3 Q-69 2 -75 -4');
const curledHead = new Path2D('M-7 -6 Q-14 -18 -8 -33 L-13 -55 Q0 -51 6 -41 Q24 -46 35 -38 L52 -47 L48 -26 Q55 -14 45 -7 Q30 4 16 -2 Z');

export function paintResident(ctx: CanvasRenderingContext2D, w: number, daylight: boolean,
  time: number, resting: boolean, attention: boolean, reading: boolean) {
  ctx.save();
  ctx.translate(w * (daylight ? .675 : .707), w * (daylight ? .464 : .499));
  ctx.scale(w / 1150, w / 1150);
  ctx.rotate(daylight ? .20 : -.154);
  ctx.fillStyle = daylight ? 'rgba(82,58,40,.24)' : 'rgba(6,7,12,.65)';
  ctx.beginPath();
  ctx.ellipse(-15, 2, 83, 6, 0, 0, 2 * Math.PI);
  ctx.fill();
  if (reading || attention) {
    ctx.fillStyle = daylight ? '#ebdec2' : '#c1a483';
    ctx.fill(new Path2D('M-135 6 L-113 -6 L-64 -6 L-76 8 Z'));
    ctx.strokeStyle = '#896747';
    ctx.lineWidth = 1.3;
    ctx.stroke(new Path2D('M-132 5 L-76 7 M-109 -4 L-87 -4 M-113 -1 L-91 -1 M-117 2 L-96 2'));
  }
  const coat = ctx.createLinearGradient(-64, 0, 30, -20);
  coat.addColorStop(0, daylight ? '#645850' : '#20202a');
  coat.addColorStop(.55, daylight ? '#38363a' : '#10121d');
  coat.addColorStop(.9, daylight ? '#524942' : '#26202a');
  coat.addColorStop(1, daylight ? '#967558' : '#6a4631');
  const rim = daylight ? '#fff1c8' : '#d0a067';
  ctx.fillStyle = coat;
  ctx.strokeStyle = rim;
  ctx.lineJoin = ctx.lineCap = 'round';
  ctx.lineWidth = 1.25;
  ctx.save();
  ctx.scale(1, 1 + .008 * Math.sin(time * 1.45));
  if (resting) {
    ctx.fill(sleeping);
    ctx.stroke(new Path2D('M-76 -25 Q-67 -54 -25 -57 Q4 -58 18 -49'));
    ctx.fill(curledHead);
    ctx.stroke(new Path2D('M-10 -36 L-13 -55 Q0 -51 6 -41 M35 -38 L52 -47 L48 -26 M2 -18 Q8 -14 12 -18 M29 -18 Q34 -14 39 -18'));
  } else {
    // Gravity keeps the spine upright even on the receding sill.
    ctx.rotate(daylight ? -.19 : .15);
    ctx.fill(body);
    ctx.stroke(new Path2D('M8 -89 C10 -79 21 -65 17 -47 L12 -9 Q25 -8 25 -1'));
    ctx.save();
    ctx.translate(-12, -95);
    ctx.rotate(.04 * Math.sin(time * .52) - (attention ? .13 : .02));
    ctx.translate(12, 95);
    ctx.fill(new Path2D('M-8 -131 L11 -151 L13 -122 Z'));
    ctx.fill(head);
    ctx.save();
    ctx.translate(-24, -127);
    ctx.rotate((attention ? .24 : .1) * Math.pow(Math.max(0, Math.sin(2.2 * time)), 22));
    ctx.translate(24, 127);
    ctx.fill(ear);
    ctx.stroke(new Path2D('M-38 -148 L-38 -157 Q-28 -152 -19 -136'));
    ctx.restore();
    ctx.stroke(new Path2D('M-15 -138 L-7 -137 L11 -151 L12 -128 Q16 -125 17 -118 L24 -114 L22 -110 M16 -107 L31 -105 M14 -105 L28 -100'));
    ctx.fillStyle = rim;
    ctx.beginPath();
    ctx.ellipse(10, -119, 2.1, Math.sin(time * .86) > .995 ? .4 : 2.8, .25, 0, 7);
    ctx.fill();
    ctx.restore();
    ctx.strokeStyle = daylight ? '#ac6745' : '#885544';
    ctx.lineWidth = 3.5;
    ctx.stroke(new Path2D('M-31 -91 Q-9 -82 8 -90'));
    ctx.fillStyle = rim;
    ctx.beginPath(); ctx.arc(6, -85, 3, 0, 7); ctx.fill();
  }
  ctx.restore();
  // A fixed root with two moving control points makes the tail settle on the wood.
  ctx.beginPath();
  ctx.moveTo(-48, -10);
  const sway = Math.sin(time * .84);
  ctx.bezierCurveTo(-55, 6, -10, 4, 25, 6);
  ctx.bezierCurveTo(52, 9, 72, -4 + 3 * sway, 70 + sway * 4, -14 + 6 * sway);
  ctx.strokeStyle = coat;
  ctx.lineWidth = 12;
  ctx.stroke();
  ctx.restore();
}
