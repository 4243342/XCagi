// Portrait-space landmarks, in the original 1086 × 1448 art.
export function facePainter(art) {
  const canvas = document.createElement('canvas')
  canvas.width = 328
  canvas.height = 270
  const c = canvas.getContext('2d')
  c.translate(-492, -326)
  function glow(x, y, w, h, color) {
    c.save()
    c.translate(x, y)
    c.scale(w, h)
    const fill = c.createRadialGradient(0, 0, 0, 0, 0, 1)
    fill.addColorStop(0, color)
    fill.addColorStop(.68, color)
    fill.addColorStop(1, color.slice(0, 7) + '00')
    c.fillStyle = fill
    c.fillRect(-1, -1, 2, 2)
    c.restore()
  }
  // Each eye runs from its outer corner to the tear duct in portrait coordinates.
  // Keep the fringe outside the lid mask and use one shared edge for skin and lashes.
  const eyes = [
    {mask:'M520 379 Q536 377 558 366 Q594 360 621 378 L639 402 Q632 413 599 413 Q551 414 525 390Z',
     open:[531,386,558,375,603,365,635,400], shut:[531,389,558,407,598,411,635,400],
     smile:[531,393,561,376,598,382,635,401], iris:[578,390,24,15], tone:'#fadddf'},
    {iris:[729,432,18,13]}
  ].map(e=>{
    if(!e.mask)return e
    const tile=document.createElement('canvas')
    tile.width=328;tile.height=155
    const t=tile.getContext('2d')
    t.translate(-492,-326)
    const shape=new Path2D(e.mask)
    const y=e.iris[1]
    const skin=t.createLinearGradient(0,y-23,0,y+24)
    skin.addColorStop(0,e.tone)
    skin.addColorStop(.56,'#fadde5')
    skin.addColorStop(1,'#fbd7df')
    t.fillStyle=t.strokeStyle=skin
    t.filter='blur(3px)';t.lineWidth=5;t.stroke(shape);t.fill(shape)
    t.filter='none';t.fill(shape)
    return {...e,tile}
  })
  // Right eyelid in the original three-quarter view. Carry the painted lash
  // band down to the lower lid. Never move the bangs or temple with the lid.
  function rightLid() {
    const x0=706,y0=402,w=78,h=67
    const patch=document.createElement('canvas')
    patch.width=w;patch.height=h
    const p=patch.getContext('2d')
    p.drawImage(art,x0,y0,w,h,0,0,w,h)
    const src=p.getImageData(0,0,w,h).data
    const out=p.createImageData(w,h)
    const clamp=v=>Math.max(0,Math.min(1,v))
    const ease=v=>clamp(v)**2*(3-2*clamp(v))
    // x, inside of upper lash, bottom rim, depth of lash texture
    const points=[
      [708,434,434,0],[711,433,439,4],[716,429,441,6],[722,424,443,7],
      [730,421,446,7],[739,421,450,8],[746,422,453,9],[752,424,455,9],
      [760,429,455,10],[766,435,452,12],[772,440,449,13],[779,444,444,8]
    ]
    const columns=Array.from({length:w},(_,i)=>{
      const x=x0+i
      const j=points.findIndex(a=>a[0]>=x)
      if(j<1)return
      const a=points[j-1],b=points[j],u=(x-a[0])/(b[0]-a[0])
      const [,upper,lower,depth]=a.map((v,k)=>v+u*(b[k]-v))
      const t=(x-709)/70
      const arch=4*t*(1-t)
      return {upper,lower,depth,arch,shut:438+6*t+7.4*arch,smile:438+6*t-10*arch}
    })
    function sample(i,y,ch){
      const f=Math.max(0,Math.min(h-1.001,y-y0)),lo=Math.floor(f)
      const k=(lo*w+i)*4+ch
      return src[k]+(src[k+w*4]-src[k])*(f-lo)
    }
    return (amount,joy)=>{
      out.data.fill(0)
      for(let i=0;i<w;i++){
        const col=columns[i]
        if(!col)continue
        const {upper,lower,depth,arch,shut,smile}=col
        const x=x0+i, closed=shut+joy*(smile-shut)
        const top=upper+(closed-upper)*amount-1.3*arch*Math.sin(Math.PI*amount)
        const base=lower+(closed-lower)*amount
        const thickness=depth*(1-.46*amount)*(1-.66*amount*(1-ease((x-710)/38)))
        for(let y=y0;y<y0+h;y++){
          const coverage=ease((x-708)/5)*ease((779-x)/7)*ease((x+.88*y-1081)/4)
          const mask=coverage*ease((y-upper+depth+7)/5)*ease((lower+7-y)/5)
          if(mask===0)continue
          const lash=ease((y-top+thickness+2)/2.5)*ease((top-y+1.1)/1.4)
          const visible=ease((y-top+.6)/1.2)*ease((base-y+1)/1.6)*(1-ease((amount-.88)/.12))
          const k=((y-y0)*w+i)*4
          out.data[k+3]=255*mask
          const tint=clamp((y-415)/42)
          for(let ch=0;ch<3;ch++){
            const skin=ch===0?250:ch===1?221-4*tint:230-5*tint
            const original=src[k+ch]
            const under=skin+(original-skin)*visible
            const sy=upper+(y-top)*depth/Math.max(.1,thickness)
            const ink=sample(i,sy,ch)
            const pigment=ink+(Math.min(ink,ch===0?103:ch===1?65:87)-ink)*ease(amount/.5)
            const target=under+(pigment-under)*lash
            out.data[k+ch]=target
          }
        }
      }
      p.putImageData(out,0,0)
      c.save();c.globalAlpha=ease(amount/.14);c.drawImage(patch,x0,y0);c.restore()
    }
  }
  const paintRightLid=rightLid()
  function eye(right, amount, joy, dx, dy) {
    const blinkAmount=Math.min(1,amount*1.08)
    if(right&&blinkAmount>=.14)return paintRightLid(blinkAmount,joy)
    if(right)amount=0
    const e=eyes[+right], [x,y,rx,ry]=e.iris
    const peak=right?0:blinkAmount
    const line=right?[775,443,765,421,737,411,711,437]:e.open.map((v,k)=>v+peak*(e.shut[k]+joy*(e.smile[k]-e.shut[k])-v))
    const [ax,ay,bx,by,cx,cy,ex,ey]=line
    const dir=1
    c.save()
    if(amount>0)c.drawImage(e.tile,492,326)
    c.save()
    c.beginPath();c.moveTo(ax,ay);c.bezierCurveTo(bx,by,cx,cy,ex,ey)
    const gap=(1-peak)
    c.bezierCurveTo(cx,cy+gap*(right?35:38),bx,by+gap*(right?40:42),ax,ay)
    c.clip()
    c.drawImage(art,500,350,310,130,500,350,310,130)
    c.save();c.beginPath();c.ellipse(x,y,rx,ry,right?.4:.1,0,Math.PI*2);c.clip()
    c.drawImage(art,x-40,y-28,80,56,x-40+dx*.55,y-28+dy,80,56)
    glow(x+dx*.55-4,y-5,2.8,3.1,'#fffaffdc')
    glow(x+dx*.55+8,y+7,2,1.7,'#d2f8ffce')
    c.restore();c.restore()
    c.restore()
    if(right&&blinkAmount>0)return paintRightLid(blinkAmount,joy)
    if(amount===0)return
    c.save()
    const weight=8-3*amount
    const shade=c.createLinearGradient(ax,ay,ex,ey)
    shade.addColorStop(0,'#62384d');shade.addColorStop(.42,'#43263e');shade.addColorStop(1,'#a46879')
    c.fillStyle=shade
    c.beginPath();c.moveTo(ax-dir*14,ay-7)
    c.quadraticCurveTo(ax-dir*4,ay-2,ax,ay-weight*.56)
    c.bezierCurveTo(bx,by-weight*1.25,cx,cy-weight,ex,ey)
    c.bezierCurveTo(cx,cy-1,bx,by+1,ax,ay+3)
    c.quadraticCurveTo(ax-dir*8,ay,ax-dir*14,ay-7);c.fill()
    for(let i=0;i<4;i++){
      const u=.025+i*.060, v=1-u
      const at=(a,b,d,f)=>v*v*v*a+3*v*v*u*b+3*v*u*u*d+u*u*u*f
      const px=at(ax,bx,cx,ex),py=at(ay,by,cy,ey)-weight*.5
      c.beginPath();c.moveTo(px,py)
      c.quadraticCurveTo(px-6*dir,py-3,px-(10-i)*dir,py-9+i)
      c.quadraticCurveTo(px-3*dir,py-3,px+5*dir,py+1);c.fill()
    }
    c.restore()
  }
  function mouth(open, round, joy) {
    if (open < .015 && joy < .02) return
    c.save()
    c.translate(649, 526)
    c.rotate(.223)
    glow(0, 0, 56, 14, '#ffe5ec')
    const w = 33 + 5 * joy - 15 * round * open
    const top = 2 - 6 * open
    const h = 1.4 + 23 * open + joy * 1.3
    const lip=c.createLinearGradient(0,-3,0,h)
    lip.addColorStop(0,'#843851');lip.addColorStop(1,'#d5627b')
    c.fillStyle=lip
    c.lineWidth = 1.6
    c.strokeStyle = '#a94b61'
    c.beginPath()
    c.moveTo(-w, -joy * 4)
    c.bezierCurveTo(-w * .5, top, w * .54, top, w, -joy * 4)
    c.bezierCurveTo(w * .55, h * 1.24, -w * .55, h * 1.24, -w, -joy * 4)
    c.fill()
    c.stroke()
    c.clip()
    c.fillStyle = '#f68c9b'
    c.beginPath()
    c.ellipse(0, h, .78 * w, h * .5, 0, 0, Math.PI * 2)
    c.fill()
    const teeth=Math.min(1,(.83-round)/.24,(open-.11)/.21)
    if(teeth>0){
      c.globalAlpha=teeth*teeth*(3-2*teeth)
      c.fillStyle = '#fff5f0'
      c.beginPath()
      c.moveTo(-w, -10)
      c.lineTo(w, -10)
      c.lineTo(w * .77, 0)
      c.quadraticCurveTo(0, 6, -w * .78, 0)
      c.fill()
    }
    c.restore()
  }
  function paint({ blink, wink, joy, open, round, gaze }) {
    c.drawImage(art, 492, 326, 328, 270, 492, 326, 328, 270)
    if (joy > 0) {
      c.globalAlpha = .165 * joy
      glow(571, 441, 55, 23, '#ff879c')
      glow(721, 473, 29, 17, '#ff879c')
      c.globalAlpha = 1
    }
    eye(false, Math.max(blink, wink), Math.max(joy, wink), gaze, 0)
    eye(true, blink, joy, gaze, 1)
    mouth(open, round, joy)
  }
  return { canvas, paint }
}
