// Portrait-space landmarks, in the original 1086 × 1448 art.
export function facePainter(art) {
  const canvas = document.createElement('canvas')
  canvas.width = 656; canvas.height = 540
  const c = canvas.getContext('2d')
  c.setTransform(2,0,0,2,-984,-652)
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
    {mask:'M527 383 Q546 370 575 367 Q608 363 633 397 L618 407 Q558 420 533 394Z',
     line:[539,388,558,604,634,400], top:[378,374], bottom:[407,411], seam:[405,410],
     iris:[578,390,23.6,18,.12], scale:1},
    {mask:'M709 432 Q729 406 751 413 Q778 418 781 432 L780 443 L769 452 Q762 467 731 450 L710 440Z',
     line:[769,444,759,734,711,437], top:[418,414], bottom:[461,447], seam:[458,446],
     iris:[729,433,19.5,16,.43], scale:-.76}
  ]
  const skin=canvas.cloneNode(), t=skin.getContext('2d')
  t.setTransform(c.getTransform())
  t.drawImage(art,492,326,328,270,492,326,328,270)
  // Retain the hairline on both sides when painting the sockets.
  t.clip(new Path2D('M529 360 H800 V404 L767 462 H520 Z'))
  for(const e of eyes){
    const path=new Path2D(e.mask), [x,y]=e.iris, [ax,ay,,,ex,ey]=e.line
    const veil=t.createLinearGradient(0,y-24,0,y+23)
    veil.addColorStop(0,'#f3cbd9');veil.addColorStop(.62,'#ffe1e8');veil.addColorStop(1,'#f6ccd6')
    t.fillStyle=t.strokeStyle=veil
    t.filter='blur(3px)';t.lineWidth=4.2;t.stroke(path);t.fill(path)
    t.filter='none';t.fill(path)
    e.ink=c.createLinearGradient(ax,ay,ex,ey)
    ;['#743e50','#482b42','#48314d','#72495d','#b0657412'].forEach((v,i)=>e.ink.addColorStop(i/4,v))
    e.white=c.createLinearGradient(x,y-18,x,y+17)
    e.white.addColorStop(0,'#86688b');e.white.addColorStop(.66,'#eadbea');e.white.addColorStop(1,'#fbe9f0')
    e.corners=c.createLinearGradient(ax,ay,ex,ey)
    ;['#9a4e615a','#a74e6700','#9f547000','#ffdee9ab'].forEach((v,i)=>e.corners.addColorStop(i/3,v))
  }
  // Sample the original brushwork only inside the current upper or lower rim.
  function rim(x,y,offset,alpha){
    c.save();c.clip();c.globalAlpha=alpha
    c.drawImage(art,x-66,y-35,134,74,x-66,y-35+offset,134,74)
    c.restore()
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
    c.globalAlpha=1-.76*k
    glow(ax+2*s,ay,26*a,20*a,'#c5566b8c',.14)
    if(k<1){
      c.globalAlpha=1;c.save()
      curve(by,cy);c.bezierCurveTo(cx,my,bx,ly,ax,ay);c.clip()
      c.fillStyle=white;c.fillRect(x-65,y-24,135,57)
      c.fillStyle=corners;c.fillRect(x-65,y-24,135,57)
      c.save()
      c.translate(dx*.82*a+(right ? .8 : 0),dy*.66*a+1.35*k)
      c.beginPath();c.ellipse(x,y,rx,ry,angle,0,Math.PI*2);c.clip()
      c.drawImage(art,x-27,y-21,54,42,x-27,y-21,54,42)
      glow(x+(right?-2:1),y-5,1.5+spark*.64,1.7+spark*.64,'#fffafcdd')
      c.restore()
      curve(by,cy);c.lineWidth=12*a;c.strokeStyle='rgba(76,44,76,'+(.14+.36*k*k)+')';c.shadowBlur=7;c.shadowColor='#34163081';c.stroke()
      c.restore()
      curve(ly,my);c.bezierCurveTo(cx,my+12*a,bx,ly+20*a,ax-9*s,ay+4*a)
      rim(x,y,at(0,ly-bottom[0],my-bottom[1],0,.5)-.55,.85*(1-k)**2)
      c.globalAlpha=(1-k)*.7
      curve(ly,my);c.lineWidth=1.2*a;c.strokeStyle='#be748679';c.stroke()
    }
    c.globalAlpha=1
    const w=(11.9-6.6*k)*a
    curve(by-w-9*a,cy-w-7*a);c.lineWidth=1.35*a;c.strokeStyle='#ad59655b';c.stroke()
    c.fillStyle=ink;c.globalAlpha=.37
    curve(by,cy);c.bezierCurveTo(cx,cy-.72*w,bx,by-1.53*w,ax-7*s,ay-4*a);c.fill()
    c.globalAlpha=1
    curve(by,cy);c.bezierCurveTo(cx,cy-.69*w,bx,by-1.31*w,ax,ay-(6-3*k)*a)
    c.quadraticCurveTo(ax-8*s,ay-2*a,ax-20*s,ay+(right?2:-5)*a)
    c.quadraticCurveTo(ax-6*s,ay+1.5*a,ax,ay+1)
    c.shadowColor='#b44d6754';c.shadowBlur=7;c.shadowOffsetY=-3
    c.fill();c.shadowBlur=c.shadowOffsetY=0
    rim(x,y,at(0,by-top[0],cy-top[1],0,.5),.17*(1-k)**2)
    c.globalAlpha=1-k
    c.beginPath();c.moveTo(ax-10*s,ay-7*a)
    c.quadraticCurveTo(ax-3*s,ay-3*a,ax+11*s,ay-13*a)
    c.quadraticCurveTo(ax+4*s,ay-7*a,ax+6*s,ay+5*a);c.fill()
    curve(by-.87*w,cy-.62*w);c.lineWidth=1.08*a;c.strokeStyle='#e7b6d144';c.stroke()
    // Both roots stay on the lash band as the tips roll over the cornea.
    for(const u of [.038,.173,.31,.62,.78]){
      const px=at(ax,bx,cx,ex,u),py=at(ay,by,cy,ey,u)-w*(.41-.23*k)
      const len=(1-.45*u)*(.8+.06*k),tipX=px-(14-8*u)*len*s
      const tipY=py+(15.5*k-8.4+1.8*Math.cos(30*u))*a*len
      c.globalAlpha=(.81+.19*k)*(1-u*k)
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
      c.globalAlpha = .14 * joy + .18 * act.blush
      glow(571, 432, 76, 37, '#ff89a3',.09)
      glow(723, 469, 49, 26, '#ff89a3',.1)
      c.globalAlpha = 1
    }
    const dy=3.4*chin-2.05*glance+act.aimY*4
    const lid=Math.max(blink,act.giggle)
    eye(false, Math.max(lid,wink), joy, gaze, dy, act.spark, Math.max(wink,act.giggle))
    eye(true, lid, joy, gaze, dy+.35, act.spark, .19*wink+act.giggle)
    // Rejoin the translucent strands that cross the eye masks in the original portrait.
    c.strokeStyle='#fbe9ffad';c.lineWidth=1.1
    c.beginPath();c.moveTo(597,355);c.quadraticCurveTo(577,375,551,387)
    c.moveTo(739,402);c.quadraticCurveTo(726,421,704,436)
    c.moveTo(771,402);c.quadraticCurveTo(767,418,760,430);c.stroke()
    c.fillStyle='#e4c5f2b0';c.beginPath();c.moveTo(736,400)
    c.quadraticCurveTo(721,434,699,442);c.quadraticCurveTo(715,429,736,400);c.fill()
    glow(711,436,6,5,'#f2d4ef70',.16)
    const breath=(1-chin)*(.32*act.wide+.045*act.curious)
    mouth(Math.max(open,breath,.28*act.giggle),Math.min(1,round+.48*act.wide),joy*(1-.86*act.wide),act)
  }
  return { canvas, paint }
}
