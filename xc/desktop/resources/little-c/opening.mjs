import {paintPlatform} from './platform.mjs'
import { cues } from './opening-cues.mjs'
const chapters=['认识修茈','管理软件','数字员工','定制服务','合作咨询']
const gestures=['wave','idle','nod','tilt','idle','nod','idle','think','idle','nod','smile','tilt','idle','nod','idle','think','idle','nod','tilt','idle','wave','idle','nod','idle','smile']
export function opening(seconds) {
  const i=Math.max(0,cues.findLastIndex(c=>c[0]<=seconds))
  const [start,title,detail,lines]=cues[i],age=seconds-start
  const text=lines.find(([end])=>age<end)?.[1]||''
  return {i,age,title,detail,text,gesture:gestures[i],seconds}
}
export function paintOpening(c,frame){
  const {i,age,title,detail,seconds}=frame
  const part=Math.floor(i/5),accent=['#5944c5','#1e59bb','#6340b2','#006f79','#6943b1'][part]
  const box=(x,y,w,h,r,color)=>{
    c.fillStyle=color;c.beginPath();c.roundRect(x,y,w,h,r);c.fill()
  }
  const label=(s,x,y,size,color='#172451',weight=600)=>{
    c.fillStyle=color;c.font=weight+' '+size+'px "PingFang SC",system-ui';c.fillText(s,x,y)
  }
  c.save()
  const bg=c.createLinearGradient(0,0,1400,900)
  bg.addColorStop(0,'#fafbff');bg.addColorStop(.65,'#eef1ff');bg.addColorStop(1,'#d3dafa')
  box(0,0,1600,900,0,bg)
  if(frame.lesson){c.restore();return paintPlatform(frame,label,box)}
  c.translate(1340,320)
  for(let j=0;j<12;j++){
    c.rotate(.16)
    c.strokeStyle=accent+'22';c.lineWidth=3;c.beginPath()
    c.ellipse(0,0,460+14*Math.sin(seconds+j*.18),160+j*10,0,0,Math.PI*2);c.stroke()
  }
  c.restore()
  label('XCAGI    /    修茈科技',84,111,45,accent,700)
  label('0'+(part+1)+'    '+chapters[part],1225,111,44,accent)
  box(84,168,1432,3,1,'#ccd4ed')
  c.save()
  c.translate(0,28*Math.exp(-age*6))
  label(title,80,424,Math.min(118,Math.floor(1380/title.length)),'#162555',700)
  label(detail,88,562,58,accent,500)
  c.restore()
  chapters.forEach((s,j)=>{
    box(84+290*j,707,268,101,26,j===part?accent:'#ffffffbe')
    label(s,134+290*j,773,42,j===part?'white':'#596589')
  })
  box(0,885,1600*seconds/300,15,0,accent)
}
