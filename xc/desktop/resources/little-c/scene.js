import { outputs } from './outputs.js'
import { makeHost } from './rig.js'
import { performer } from './acting.mjs'
import { director } from './motion.mjs'

const {sin,cos,PI,min,max}=Math
const gold='#ffdfa6', white='#fff9f2', serif='"Songti SC",STSong,serif'
function star(c,x,y,r,opacity){
  c.save();c.translate(x,y);c.globalAlpha*=opacity;c.fillStyle=white
  c.beginPath();c.moveTo(0,-r)
  for(let k=0;k<4;k++){c.quadraticCurveTo(0,0,r,0);c.rotate(PI/2)}
  c.fill();c.restore()
}
function text(c,str,x,y,size,face,color,weight='500',spacing=0){
  c.font=weight+' '+size+'px '+face;c.letterSpacing=spacing+'px';c.fillStyle=color;c.fillText(str,x,y)
}
function emblem(c,x,y,scale){
  c.save();c.translate(x,y);c.scale(scale,scale)
  c.lineWidth=4.3;c.strokeStyle=white
  c.stroke(new Path2D('M4 4L42 42Q66 64 85 37M4 45L40 9Q65 -5 85 12M18 45L47 16Q61 4 78 17M17 5L49 36Q63 46 77 31'))
  text(c,'XCAGI',104,38,36,'Arial',white,'600',4)
  c.fillStyle='#ffe6bb99';c.fillRect(273,10,1.5,33)
  text(c,'AI 虚拟主播',300,36,29,'system-ui',white,'400',3);c.restore()
}
function title(c,t){
  c.save();c.translate(140,409)
  c.shadowColor='#4c2e87';c.shadowBlur=13
  text(c,'小',0,79,154,serif,white,'600')
  text(c,'C',155,78,208,'Baskerville,serif',gold,'italic 400')
  c.lineWidth=1.3;c.strokeStyle='#ffdcaaad'
  c.beginPath();c.ellipse(205,5,184,42,-.39,-1.12,2.14);c.stroke()
  star(c,354,-79,14+3*sin(t*2.4),1);star(c,379,-64,5,.91)
  text(c,'星海演播室',14,157,35,serif,'#fff3db','600',16)
  c.fillStyle='#ffe1b89c';c.fillRect(284,146,57,1.4);star(c,350,146,6,1)
  c.restore()
}
export async function scene(){
  const host=document.querySelector('#host'), back=document.querySelector('#sky').getContext('2d')
  const ink=document.querySelector('#line').getContext('2d'), bay=new Image(), d=director(), perform=performer()
  const studio=outputs()
  bay.src='./little-c/studio.png'
  const [draw]=await Promise.all([makeHost(host,studio),bay.decode()])
  // Rasterize the two star glows once. Per-frame blur caused a stall for each star.
  const stars=[1.4,6.4].map(radius=>{
    const sprite=document.createElement('canvas')
    sprite.width=sprite.height=48
    const ctx=sprite.getContext('2d')
    ctx.shadowBlur=7;ctx.shadowColor='#bde6ff'
    star(ctx,24,24,radius,1)
    return sprite
  })
  let w,h,wide,fade,lastText=''
  function resize(){
    wide=host.clientWidth>=host.clientHeight
    const scale=1080/Math.max(1,min(host.clientWidth,host.clientHeight))
    w=host.clientWidth*scale;h=host.clientHeight*scale
    for(const c of [back,ink]){
      c.canvas.width=host.width;c.canvas.height=host.height
      c.setTransform(host.width/w,0,0,host.height/h,0,0)
    }
    fade=ink.createLinearGradient(0,h*(wide?.805:.68),0,h)
    fade.addColorStop(0,'#100f3000');fade.addColorStop(.63,wide?'#080d28a6':'#10102ebd');fade.addColorStop(1,'#090b23ee')
  }
  new ResizeObserver(resize).observe(host);resize()
  return {motion:d,stop:studio.stop,direct:studio.direct,play:studio.play,clearVideo:studio.clearVideo,draw(t,open,round,caption,key='idle',age=t,air,voice){
    const pose=d.sample(t,key,age,open)
    const shot=studio.sample(air?.time??t,voice?.cue??key,voice?.elapsed??age,voice?.answering)
    if(voice?.opening)shot.data=voice.opening
    const {show,focus,turn}=shot
    const point=shot.invite, glance=point+.73*focus*(1-point)
    const guide=turn*(1-pose.chin)*(1-pose.lift)*(.11+.89*glance)
    const act=perform(t,pose,guide>.045&&voice?.look==null?
      {...voice,look:guide*(wide?1.35:.62),horizon:guide*(wide?-.12:-1.2)}:voice)
    if(host.dataset.emotion!==act.name)host.dataset.emotion=act.name
    const scale=1.052+.009*sin(.32*t)+.056*(1-show)+.068*focus, bw=max(w,h*bay.width/bay.height)*scale,bh=bw*bay.height/bay.width
    back.drawImage(bay,(w-bw)*(wide?.51-.18*show:.52-.064*show)+9*sin(.29*t),(h-bh)*.44,bw,bh)
    for(let i=0;i<96;i++){
      back.globalAlpha=.53+.44*sin(t*(1+i%3*.24)+i)
      back.drawImage(stars[i%7===0?1:0],(i*457.14+76)%w-24,h*(.012+.554*((.1967*i)%1))-24)
    }
    back.globalAlpha=1
    const u=act.name==='surprise'?act.age:(t+1.6)%9.8
    if(u<1.75){
      const x=w*(.5-.36*u),y=h*.04+u*185
      const tail=back.createLinearGradient(x,y,x+216,y-105)
      tail.addColorStop(0,'#fffdee');tail.addColorStop(1,'#add4ff00')
      back.globalAlpha=sin(PI*u/1.75)**2;back.strokeStyle=tail;back.lineWidth=2
      back.beginPath();back.moveTo(x,y);back.lineTo(x+216,y-105);back.stroke();back.globalAlpha=1
    }
    draw(t,pose,open,round,act,1.007+.013*(1-cos(.51*t))+.018*pose.focus+.009*act.blush+.008*act.focus,air,shot,w,h,back.canvas)
    ink.clearRect(0,0,w,h);ink.fillStyle=fade;ink.fillRect(0,0,w,h)
    for(let i=0;i<18;i++){
      const x=(i*313.87+23*sin(t*.68+i))%w
      if(!show&&Math.abs(x/w-(wide?.68:.58))>.21)star(ink,x,h-(i*129+t*(13+i%7))%h,2+i%8,.24+.22*sin(i+1.6*t))
    }
    const crown=ink.createLinearGradient(0,0,0,wide?118:174)
    crown.addColorStop(0,'#070d26cd');crown.addColorStop(1,'#070d2600')
    ink.fillStyle=crown;ink.fillRect(0,0,w,200)
    ink.save();ink.shadowBlur=8;ink.shadowColor='#061029'
    emblem(ink,wide?78:58,wide?52:71,wide?.81:.84);ink.restore()
    if(wide){ink.save();ink.globalAlpha=max(0,1-show*3);if(show<.334)title(ink,t);ink.restore()}
    else{
      text(ink,'小C',w-234,117,50,serif,white,'600',3)
      star(ink,w-141,101,10,1);text(ink,'星海',w-118,111,24,serif,gold,'600',4)
    }
    const x=wide?505+(w*(.746-.143*focus)-505)*show:w/2,y=wide?963:1545+70*show
    ink.save();ink.shadowBlur=12;ink.shadowColor='#101335';ink.shadowOffsetY=3
    ink.textAlign='center'
    const words=caption.replace(/[。，！]$/,'')
    const size=min(wide?45:56,(wide?830+30*show+465*focus:945)/max(1,words.length)-1)
    text(ink,words,x,y,size,'"PingFang SC",system-ui',white,'500',1)
    ink.restore()
    const mid=x
    ink.fillStyle=gold
    for(let i=-12;i<=12;i++){
      const amp=2+(5+open*19)*(1-Math.abs(i)/13)*(.6+.39*sin(t*7+i*4.71))
      ink.fillRect(mid+i*8,y+53-amp,3,2*amp)
    }
    if(lastText!==caption){ink.canvas.textContent=lastText=caption}
    return act.name
  }}
}
