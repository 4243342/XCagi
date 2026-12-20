// Portrait-space landmarks, in the original 1086 × 1448 art.
export function facePainter(art) {
  const canvas = document.createElement('canvas')
  canvas.width = 328
  canvas.height = 270
  const c = canvas.getContext('2d')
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
  // Cubics follow the near and far eyelids from temple to tear duct.
  const eyes = [
    {mask:'M525 382 Q550 374 566 366 L584 364 574 375 590 365 Q618 370 635 399 L614 409 Q570 414 542 398Z',
     open:[533,387,558,375,602,371,634,400], lower:[556,407,591,409],
     shut:[532,387,559,405,598,413,633,400], iris:[578,390,23.4,18], scale:1},
    {mask:'M705 433 Q721 416 733 411 Q750 410 764 419 L780 429 783 433 777 445 769 456 Q758 467 709 441Z',
     open:[776,444,762,423,742,414,711,438], lower:[756,465,726,442],
     shut:[777,443,757,458,731,447,711,438], iris:[729,433,18.5,16], scale:-.76}
  ].map(e=>{
    const tile=canvas.cloneNode();tile.height=155
    const t=tile.getContext('2d'), path=new Path2D(e.mask), y=e.iris[1]
    t.translate(-492,-326)
    const skin=t.createLinearGradient(0,y-24,0,y+24)
    skin.addColorStop(0,'#f5cfdc');skin.addColorStop(.65,'#fde1e7');skin.addColorStop(1,'#fbd9e1')
    t.fillStyle=t.strokeStyle=skin
    t.filter='blur(2px)';t.lineWidth=4;t.stroke(path);t.fill(path)
    t.filter='none';t.fill(path)
    const white=t.createLinearGradient(0,y-14,0,y+17)
    white.addColorStop(0,'#9b7394');white.addColorStop(.63,'#e5d2e6');white.addColorStop(1,'#f9e9ef')
    return {...e,tile,white}
  })
  function eye(right, amount, joy, dx, dy, spark) {
    const e=eyes[+right], [x,y,rx,ry]=e.iris, s=e.scale
    const k=Math.min(1,amount), a=Math.abs(s), opacity=Math.min(1,k*6)
    const [ax,ay,bx,by,cx,cy,ex,ey]=e.open.map((v,i)=>{
      const raise=i===3||i===5?joy*6*a*k:0
      return v+(e.shut[i]-raise-v)*k
    })
    const [lx,ly,mx,my]=e.lower.map((v,i)=>v+([bx,by,cx,cy][i]-v)*k*k)
    c.save()
    c.globalAlpha=opacity
    c.drawImage(e.tile,492,326)
    c.globalAlpha=1
    if(k<.99){
      c.save()
      // Clip the moving iris to the aperture, never to its original position.
      const inset=3.4*a*(1-k)**2
      c.beginPath();c.moveTo(ax,ay);c.bezierCurveTo(bx,by+inset,cx,cy+inset,ex,ey)
      c.bezierCurveTo(mx,my,lx,ly,ax,ay);c.clip()
      c.fillStyle=e.white;c.fillRect(x-68,y-24,136,52)
      c.translate(dx*.83*a,dy*.69*a)
      c.beginPath();c.ellipse(x,y,rx,ry,right?.43:.12,0,Math.PI*2);c.clip()
      c.drawImage(art,x-27,y-21,54,42,x-27,y-21,54,42)
      glow(x-5,y-5,2.7+spark*.68,2.9+spark*.68,'#fffaffcb')
      glow(x+7,y+6,1.8,1.3,'#d2f8ffbf')
      c.restore()
      c.beginPath();c.moveTo(ex,ey);c.bezierCurveTo(mx,my,lx,ly,ax,ay)
      c.strokeStyle='rgba(154,77,98,'+(.46*4*k*(1-k))+')';c.lineWidth=a;c.stroke()
    }
    if(k>0){
      c.globalAlpha=opacity
      const weight=(8.3-2.6*k)*a
      c.strokeStyle='#ae526538';c.lineWidth=1.25*a
      c.beginPath();c.moveTo(ax+6*s,ay-7*a)
      c.bezierCurveTo(bx,by-13*a,cx,cy-12*a,ex-10*s,ey-5*a);c.stroke()
      const shade=c.createLinearGradient(ax,ay,ex,ey)
      shade.addColorStop(0,'#754159');shade.addColorStop(.36,'#583149');shade.addColorStop(.82,'#8d5264');shade.addColorStop(1,'#bc798350')
      c.fillStyle=shade
      c.shadowColor='#a34d695e';c.shadowBlur=3;c.shadowOffsetY=-1.8
      c.beginPath();c.moveTo(ax-9*s,ay-4*a)
      c.quadraticCurveTo(ax-3*s,ay-1,ax,ay-weight*.5)
      c.bezierCurveTo(bx,by-weight*1.15,cx,cy-weight*.55,ex,ey)
      c.bezierCurveTo(cx,cy+weight*.18,bx,by+weight*.28,ax,ay+1)
      c.quadraticCurveTo(ax-5*s,ay,ax-9*s,ay-4*a);c.fill()
      c.shadowBlur=0;c.shadowOffsetY=0
      for(let i=0;i<3;i++){
        const u=.029+i*.068, v=1-u
        const at=(b,d,f,h)=>v*v*v*b+3*v*v*u*d+3*v*u*u*f+u*u*u*h
        const px=at(ax,bx,cx,ex),py=at(ay,by,cy,ey)
        const curl=(k*17-10+i*.55)*a
        c.beginPath();c.moveTo(px,py-2*a)
        c.quadraticCurveTo(px-6*s,py+.26*curl,px-(12-i)*s,py+curl)
        c.quadraticCurveTo(px-4*s,py+.69*curl,px+3*s,py+.9*a);c.fill()
      }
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
    c.drawImage(art, 492, 326, 328, 270, 492, 326, 328, 270)
    if (joy+act.blush > 0) {
      c.globalAlpha = .19 * joy + .26 * act.blush
      glow(570, 442, 64, 32, '#ff829e',.09)
      glow(720, 474, 43, 25, '#ff829e',.12)
      c.globalAlpha = 1
    }
    const dy=2.2*chin-2.05*glance+act.aimY*4
    const lid=Math.max(blink,act.giggle)
    eye(false, Math.max(lid,wink), Math.max(joy,wink), gaze, dy, act.spark)
    eye(true, lid, joy, gaze, dy+.35, act.spark)
    const breath=(1-chin)*(.32*act.wide+.045*act.curious)
    mouth(Math.max(open,breath,.28*act.giggle),Math.min(1,round+.48*act.wide),joy*(1-.86*act.wide),act)
  }
  return { canvas, paint }
}
