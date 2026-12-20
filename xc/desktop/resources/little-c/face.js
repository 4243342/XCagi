// Portrait-space landmarks, in the original 1086 × 1448 art.
export function facePainter(art) {
  const canvas = document.createElement('canvas')
  canvas.width = 656
  canvas.height = 540
  const c = canvas.getContext('2d')
  c.scale(2,2)
  c.translate(-492, -326)
  function glow(x, y, w, h, color, core=.68) {
    c.save()
    c.translate(x, y)
    c.scale(w, h)
    const fill = c.createRadialGradient(0, 0, 0, 0, 0, 1)
    fill.addColorStop(0, color)
    fill.addColorStop(core, color)
    fill.addColorStop(1, color.slice(0, 7) + '00')
    c.fillStyle = fill
    c.fillRect(-1, -1, 2, 2)
    c.restore()
  }
  // A single line of ink follows each lid from open to shut. Coordinates run
  // from temple to tear duct, with a shorter, steeper arc on the far side.
  const eyes = [
    {mask:'M526 381 Q551 368 567 366 L581 366 Q606 363 636 397 L618 406 Q565 419 534 394Z',
     line:[537,388,558,606,634,400], top:[377,372], bottom:[407,412], seam:[405,410],
     iris:[578,390,23.6,18,.12], scale:1},
    {mask:'M708 432 Q725 407 751 412 Q774 419 782 439 L774 450 Q762 466 730 448 L709 440Z',
     line:[772,445,757,732,711,437], top:[424,414], bottom:[462,449], seam:[458,446],
     iris:[729,433,19.5,16,.43], scale:-.76}
  ]
  const skin=canvas.cloneNode(), t=skin.getContext('2d')
  t.setTransform(2,0,0,2,-984,-652)
  t.drawImage(art,492,326,328,270,492,326,328,270)
  for(const e of eyes){
    const path=new Path2D(e.mask), [x,y]=e.iris, [ax,ay,,,ex,ey]=e.line
    const veil=t.createLinearGradient(0,y-28,0,y+26)
    veil.addColorStop(0,'#f4cddb');veil.addColorStop(.6,'#fee3e9');veil.addColorStop(1,'#fbd9e1')
    t.fillStyle=t.strokeStyle=veil
    t.filter='blur(4px)';t.lineWidth=5;t.stroke(path);t.fill(path)
    t.filter='none';t.fill(path)
    e.ink=c.createLinearGradient(ax,ay,ex,ey)
    ;['#6f374c','#562e42','#44273d','#714056','#a9617020'].forEach((v,i)=>e.ink.addColorStop(i/4,v))
    e.white=c.createLinearGradient(x,y-18,x,y+17)
    e.white.addColorStop(0,'#9a7190');e.white.addColorStop(.62,'#eadbea');e.white.addColorStop(1,'#fae7ec')
    e.corners=c.createLinearGradient(ax,ay,ex,ey)
    ;['#8b405866','#a74e6700','#9f547000','#ffdee9a4'].forEach((v,i)=>e.corners.addColorStop(i/3,v))
  }
  function eye(right, k, joy, dx, dy, spark, squeeze) {
    const {line:[ax,ay,bx,cx,ex,ey],top,bottom,seam,iris:[x,y,rx,ry,angle],scale:s,ink,white,corners}=eyes[+right]
    const a=Math.abs(s), lift=a*(5*joy+10.5*squeeze)
    const by=top[0]+(seam[0]-top[0]-lift)*k, cy=top[1]+(seam[1]-top[1]-lift)*k
    const lower=i=>bottom[i]-.18*lift+(seam[i]-bottom[i]-.82*lift)*k*(.56+.44*k)
    const ly=lower(0),my=lower(1)
    const curve=(y1,y2)=>{c.beginPath();c.moveTo(ax,ay);c.bezierCurveTo(bx,y1,cx,y2,ex,ey)}
    const at=(p,q,r,z,u)=>p*(1-u)**3+3*q*u*(1-u)**2+3*r*u*u*(1-u)+z*u**3
    c.save()
    c.globalAlpha=1-k
    glow(ax,ay,23*a,16*a,'#d3798e80',.13)
    c.globalAlpha=1
    if(k<1){
      c.save()
      curve(by,cy);c.bezierCurveTo(cx,my,bx,ly,ax,ay);c.clip()
      c.fillStyle=white;c.fillRect(x-65,y-24,135,57)
      c.save()
      c.translate(dx*.82*a+(right ? 1.25 : 0),dy*.66*a+1.35*k)
      c.beginPath();c.ellipse(x,y,rx,ry,angle,0,Math.PI*2);c.clip()
      c.drawImage(art,x-27,y-21,54,42,x-27,y-21,54,42)
      glow(x-4,y-5,1.85+spark*.68,2.05+spark*.68,'#fffaffde')
      glow(x+7,y+6,1.8,1.3,'#d2f8ffbf')
      c.restore()
      c.fillStyle=corners;c.fillRect(x-65,y-24,135,57)
      curve(by,cy);c.lineWidth=6*a;c.strokeStyle='#3517312e';c.shadowBlur=7;c.shadowColor='#341630ce';c.stroke()
      c.restore()
      c.globalAlpha=1-k*k
      curve(ly,my);c.lineWidth=1.18*a;c.strokeStyle='#a9617299';c.stroke()
      c.fillStyle='#a0546180';c.beginPath();c.moveTo(ax-8*s,ay-2*a)
      c.quadraticCurveTo(ax+2*s,ay+8*a,at(ax,bx,cx,ex,.21),at(ay,ly,my,ey,.21))
      c.quadraticCurveTo(ax+5*s,ay+5*a,ax+4*s,ay-6*a);c.fill()
      c.fillStyle='#a15d6d85'
      for(const u of [.09,.17,.23,.34,.49]){
        const px=at(ax,bx,cx,ex,u),py=at(ay,ly,my,ey,u)
        c.beginPath();c.moveTo(px,py);c.quadraticCurveTo(px-4*s,py,px-5*s,py+4*a)
        c.quadraticCurveTo(px-3*s,py+a,px+2*s,py);c.fill()
      }
    }
    c.globalAlpha=1
    const w=(11-5.7*k)*a
    curve(by-w-8*a,cy-w-6*a);c.lineWidth=1.2*a;c.strokeStyle='#ad59654f';c.stroke()
    c.fillStyle=ink;c.globalAlpha=.52
    curve(by,cy);c.bezierCurveTo(cx,cy-.72*w,bx,by-1.53*w,ax-7*s,ay-4*a);c.fill()
    c.globalAlpha=1
    curve(by,cy);c.bezierCurveTo(cx,cy-.69*w,bx,by-1.31*w,ax,ay-(6-3*k)*a)
    c.quadraticCurveTo(ax-8*s,ay-2*a,ax-21*s,ay-6*a)
    c.quadraticCurveTo(ax-6*s,ay+a,ax,ay+1)
    c.shadowColor='#952f5061';c.shadowBlur=5;c.shadowOffsetY=-3
    c.fillStyle=ink;c.fill();c.shadowBlur=c.shadowOffsetY=0
    c.globalAlpha=1-k
    c.beginPath();c.moveTo(ax-10*s,ay-7*a)
    c.quadraticCurveTo(ax-3*s,ay-3*a,ax+11*s,ay-11*a)
    c.quadraticCurveTo(ax+4*s,ay-6*a,ax+6*s,ay+4*a);c.fill()
    curve(by-.74*w,cy-.59*w);c.lineWidth=1.35*a;c.strokeStyle='#e7b6d151';c.stroke()
    // Both roots stay on the lash band as the tips roll over the cornea.
    for(const u of [.032,.127,.285,.428,.726]){
      const px=at(ax,bx,cx,ex,u),py=at(ay,by,cy,ey,u)-w*(.41-.23*k)
      const len=(1-.45*u)*(.8+.06*k),tipX=px-(14-8*u)*len*s
      const tipY=py+(18*k-10.6+1.6*Math.cos(30*u))*a*len
      c.globalAlpha=(1-u*.24)*(1-u*k)
      c.beginPath();c.moveTo(px-2.8*s,py)
      c.quadraticCurveTo(px-9*len*s,py+(6*k-4)*a*len,tipX,tipY)
      c.quadraticCurveTo(px-6*len*s,py+(9*k-5)*a*len,px+3*s,py);c.fill()
    }
    c.restore()
  }
  function mouth(open, round, joy, act) {
    const v=Math.min(1,open), u=round*Math.sqrt(v), smile=joy*(1-.84*u)
    c.save()
    c.translate(649+.8*v+2.1*u,525.8+.5*v)
    c.rotate(.21)
    glow(-2,-1,54,14,'#ffe4ea',.76)
    const w=32+smile*3.1-21*u-3.4*v-(1-v)*(8*act.wide+6*act.ponder+4*act.curious)
    const upper=.8-5.5*v-4*u, lower=upper+.42+24*v+5*u
    const edge=-.9-3.3*smile+3.7*u+1.6*act.focus
    const shoulder=.54+.47*u, corner=edge+.85*smile
    glow(0,lower*.82+2,22,5,'#ec819754')
    glow(4,lower*.82+3,5,.95,'#fff8f0d9')
    const lip=c.createLinearGradient(0,upper,0,lower)
    lip.addColorStop(0,'#762f49');lip.addColorStop(.53,'#b64c63');lip.addColorStop(1,'#ee8c99')
    c.beginPath()
    c.moveTo(-w,edge)
    c.bezierCurveTo(-w*shoulder,upper+.6,w*shoulder,upper-.65,w,corner)
    c.bezierCurveTo(w*shoulder,lower,-w*shoulder,lower+.9,-w,edge)
    c.fillStyle=lip;c.fill()
    c.strokeStyle='#993c54aa';c.lineWidth=1.15;c.stroke()
    c.save()
    c.clip()
    c.fillStyle='#ff9aa3'
    c.beginPath();c.ellipse(-1,lower*.92,w*.72,v*9.6,-.08,0,Math.PI*2);c.fill()
    c.globalAlpha=Math.min(.94,v*6)*(1-round)**1.35
    c.fillStyle='#fff6f3'
    c.beginPath();c.moveTo(-w,-16);c.lineTo(w,-16);c.lineTo(w*.87,corner)
    c.quadraticCurveTo(0,upper+3.6+3*v,-w*.86,edge);c.fill()
    c.restore()
    c.globalAlpha=.68*(1-u)*(1-.72*v)
    glow(-w,edge,2.2,1.4,'#843144',.26)
    glow(w,corner,2.1,1.35,'#843144',.29)
    c.restore()
  }
  function paint({ blink, wink, joy, open, round, gaze, glance, chin, act }) {
    c.drawImage(skin,492,326,328,270)
    if (joy+act.blush > 0) {
      c.globalAlpha = .19 * joy + .26 * act.blush
      glow(570, 442, 64, 32, '#ff829e',.09)
      glow(720, 474, 43, 25, '#ff829e',.12)
      c.globalAlpha = 1
    }
    const dy=3.4*chin-2.05*glance+act.aimY*4
    const lid=Math.max(blink,act.giggle)
    eye(false, Math.max(lid,wink), joy, gaze, dy, act.spark, Math.max(wink,act.giggle))
    eye(true, lid, joy, gaze, dy+.35, act.spark, .19*wink+act.giggle)
    // Rejoin the translucent strands that cross the eye masks in the original portrait.
    c.strokeStyle='#fbe9ffa1';c.lineWidth=1.05
    c.beginPath();c.moveTo(597,355);c.quadraticCurveTo(577,375,551,387)
    c.moveTo(739,402);c.quadraticCurveTo(726,421,704,436)
    c.moveTo(771,402);c.quadraticCurveTo(769,420,758,433);c.stroke()
    c.fillStyle='#e4c5f2b0';c.beginPath();c.moveTo(736,400)
    c.quadraticCurveTo(721,434,699,442);c.quadraticCurveTo(715,429,736,400);c.fill()
    glow(711,436,7,6,'#f2d4efb0',.24)
    const breath=(1-chin)*(.32*act.wide+.045*act.curious)
    mouth(Math.max(open,breath,.28*act.giggle),Math.min(1,round+.48*act.wide),joy*(1-.86*act.wide),act)
  }
  return { canvas, paint }
}
