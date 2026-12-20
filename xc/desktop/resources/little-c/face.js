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
    {mask:'M520 378 Q548 373 565 365 L583 364 571 376 591 365 Q618 370 635 399 L616 407 Q571 412 550 400Z',
     open:[531,386,558,374,602,369,635,400], lower:[554,405,595,412],
     shut:[532,389,558,404,597,410,633,400], iris:[578,390,24,15], scale:1},
    {mask:'M704 433 Q719 419 730 410 Q751 405 769 425 L777 440 772 448 760 458 Q745 459 708 440Z',
     open:[776,444,761,423,744,408,711,436], lower:[755,466,728,442],
     shut:[773,444,754,453,730,448,712,438], iris:[729,432,18,13], scale:-.76}
  ].map(e=>{
    const tile=document.createElement('canvas')
    tile.width=328;tile.height=155
    const t=tile.getContext('2d'), path=new Path2D(e.mask), y=e.iris[1]
    t.translate(-492,-326)
    const skin=t.createLinearGradient(0,y-24,0,y+24)
    skin.addColorStop(0,'#f5cfdc')
    skin.addColorStop(.65,'#fde1e7')
    skin.addColorStop(1,'#fbd9e1')
    t.fillStyle=t.strokeStyle=skin
    t.filter='blur(2px)';t.lineWidth=4;t.stroke(path);t.fill(path)
    t.filter='none';t.fill(path)
    return {...e,tile}
  })
  function eye(right, amount, joy, dx, dy, spark) {
    const e=eyes[+right], [x,y,rx,ry]=e.iris, s=e.scale
    const k=Math.min(1,amount), a=Math.abs(s)
    const [ax,ay,bx,by,cx,cy,ex,ey]=e.open.map((v,i)=>{
      const raise=i===3||i===5?joy*8*a*k:0
      return v+(e.shut[i]-raise-v)*k
    })
    const [lx,ly,mx,my]=e.lower.map((v,i)=>v+([bx,by,cx,cy][i]-v)*k*k)
    c.save()
    c.globalAlpha=Math.min(1,k*5)
    c.drawImage(e.tile,492,326)
    c.globalAlpha=1
    if(k<.99){
      c.save()
      c.beginPath();c.moveTo(ax,ay);c.bezierCurveTo(bx,by,cx,cy,ex,ey)
      c.bezierCurveTo(mx,my,lx,ly,ax,ay);c.clip()
      c.drawImage(art,500,350,310,130,500,350,310,130)
      c.beginPath();c.ellipse(x,y,rx,ry,right?.4:.1,0,Math.PI*2);c.clip()
      c.drawImage(art,x-40,y-28,80,56,x-40+dx*.87*a,y-28+dy*a,80,56)
      glow(x+dx*.64-5,y-5+dy*.6,3.1+spark,3.4+spark,'#fffaffee')
      glow(x+dx*.53+8,y+7+dy*.7,2.2,1.6,'#d2f8ffec')
      c.restore()
      c.beginPath();c.moveTo(ex,ey);c.bezierCurveTo(mx,my,lx,ly,ax,ay)
      c.strokeStyle='rgba(154,77,98,'+(.46*4*k*(1-k))+')';c.lineWidth=a;c.stroke()
    }
    if(k>0){
      c.globalAlpha=Math.min(1,k*4)
      const weight=(8.3-3.9*k)*a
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
        const u=.045+i*.066, v=1-u
        const at=(b,d,f,h)=>v*v*v*b+3*v*v*u*d+3*v*u*u*f+u*u*u*h
        const px=at(ax,bx,cx,ex),py=at(ay,by,cy,ey)
        c.beginPath();c.moveTo(px,py)
        c.quadraticCurveTo(px-4*s,py-a,px-(11-i)*s,py-(8-i)*a)
        c.quadraticCurveTo(px-3*s,py-3*a,px+4*s,py);c.fill()
      }
    }
    c.restore()
  }
  function mouth(open, round, joy, act) {
    const v=Math.min(1,open), u=round*v, lift=joy*7.4
    if(v+joy+act.ponder+act.focus<.009)return
    c.save()
    c.translate(649+1.6*v,526+1.8*v)
    c.rotate(.21)
    c.globalAlpha=Math.min(1,(open+joy+act.ponder+act.focus)*9)
    glow(0,-1,55,15,'#ffe4ea')
    const w=32+joy*6+v*3-u*19-(1-v)*(11*act.wide+9*act.ponder+5*act.curious), upper=1-6*v-4*u, lower=upper+1+25*v+4*u
    const edge=-lift-1+u*4+act.focus*2.6
    glow(0,lower*.88+2,22,5,'#f599ac44')
    glow(4,lower*.88+3,5,.93,'#fff6f3db')
    const lip=c.createLinearGradient(0,upper,0,lower)
    lip.addColorStop(0,'#62223f');lip.addColorStop(.52,'#a33e60');lip.addColorStop(1,'#ed8697')
    c.beginPath()
    c.moveTo(-w,edge)
    c.bezierCurveTo(-w*.56,upper+1,w*.54,upper-1,w,edge-.38)
    c.bezierCurveTo(w*(.54+.38*u),lower,-w*(.54+.38*u),lower+1,-w,edge)
    c.fillStyle=lip;c.fill()
    c.strokeStyle='#973f579e';c.lineWidth=1.25;c.stroke()
    c.clip()
    c.fillStyle='#ff95a0'
    c.beginPath();c.ellipse(0,lower*.94,w*.71,v*9,0,0,Math.PI*2);c.fill()
    c.globalAlpha=Math.max(0,Math.min(1,(v-.05)*7,2.4-2.6*round))
    c.fillStyle='#fff6f3'
    c.beginPath();c.moveTo(-w,-16);c.lineTo(w,-16);c.lineTo(w*.82,edge)
    c.quadraticCurveTo(0,upper+6+v*3,-w*.78,edge);c.fill()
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
    const lid=Math.max(blink,act.giggle,.255*act.blush,.12*act.focus,.118*joy)
    eye(false, Math.max(lid,wink), Math.max(joy,wink), gaze, dy, act.spark)
    eye(true, lid, joy, gaze, dy+.35, act.spark)
    const breath=(1-chin)*(.52*act.wide+.083*act.curious+.18*Math.max(0,joy-.3))
    mouth(Math.max(open,breath,.28*act.giggle),Math.min(1,round+.73*act.wide),joy*(1-.86*act.wide),act)
  }
  return { canvas, paint }
}
