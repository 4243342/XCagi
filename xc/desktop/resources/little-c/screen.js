import * as T from '../../node_modules/three/build/three.module.js'
import { paintOpening } from './opening.mjs'
const {sin,PI,min}=Math
const fade=(x,a=0,b=1)=>T.MathUtils.smoothstep(x,a,b)
const orders=[6800,9200,5400,7240],total=orders.reduce((a,b)=>a+b)
const navy='#142858',blue='#3658dc'
function paint(c,t,age){
  const box=(x,y,w,h,r,color)=>{
    c.fillStyle=color;c.beginPath();c.roundRect(x,y,w,h,r);c.fill()
  }
  const text=(s,x,y,px,color=navy,weight=600)=>{
    c.fillStyle=color;c.font=weight+' '+px+'px "PingFang SC",system-ui';c.fillText(s,x,y)
  }
  const gradient=(x,y,w,h,...stops)=>{
    const g=c.createLinearGradient(x,y,x+w,y+h)
    stops.forEach((s,i)=>g.addColorStop(i/(stops.length-1),s));return g
  }
  const header=gradient(0,0,1580,850,'#f8fbff','#edf3ff','#cbdcff','#e3daff')
  box(0,0,1600,900,0,header)
  const p=fade(age,.36,.84),out=fade(age,.03,.42)
  c.save();c.globalAlpha=1-out;c.translate(-104*out,0)
  if(out<1){
    for(let i=0;i<9;i++){
      c.beginPath();c.ellipse(1230,536+16*i,930,250+i*14,-.44,0,PI*2)
      c.strokeStyle='#ffffffa3';c.lineWidth=2;c.stroke()
    }
    c.save();c.translate(1180,418+13*sin(t*1.57));c.rotate(-.115)
    for(let i=2;i>=0;i--){
      c.save();c.translate(40*i,-41*i);c.rotate(.146*i)
      c.shadowBlur=45;c.shadowOffsetY=23;c.shadowColor='#4259b539'
      box(-260,-199,487,490,38,gradient(-230,-198,460,451,...[['#fff','#eef6ff'],['#b7edff','#7bb6ff'],['#819eff','#6262ec']][i]));c.restore()
    }
    box(-194,-128,153,21,12,navy);box(-194,-85,238,13,7,'#c1d1ef')
    for(let i=0;i<4;i++){
      const h=[78,148,110,211][i]+sin(2*t+i)*14
      box(-190+94*i,221-h,64,h,14,gradient(0,221-h,0,h,'#75d5ff','#454bf2'))
    }
    c.restore()
    text('订单变报表',98,435,135,navy,700)
    text('汇总金额，一眼看懂每笔订单',105,550,50,'#40537d',500)
    box(106,649,315,78,39,blue)
    text('4 笔  →  1 张表',134,702,39,'white')
  }
  c.restore()
  text('XCAGI   /   订单助手',105,120,46,blue,700)
  text('示例数据',1336,118,37,'#455980',500)
  if(!p)return
  c.save();c.translate(95*(1-p),0);c.globalAlpha=p
  text('订单明细',105,249,64)
  box(780,182,716,626,47,gradient(810,175,650,626,'#2646b1','#152761'))
  const merge=fade(age,1.55,2.68)
  orders.forEach((amount,i)=>{
    const q=fade(age,.32+i*.23,.86+i*.23),y=309+129*i
    c.globalAlpha=p*q
    box(102,y,615,108,22,'#ffffffd9')
    text('订单  0'+(i+1),150,y+71,43,'#425580',500)
    c.textAlign='right';text('¥ '+amount.toLocaleString('en-US'),666,y+73,48);c.textAlign='left'
    const h=amount*.021*fade(age,1.12+i*.16,2.1+i*.16)
    box(864+i*147,686-h,105,h,12,gradient(0,477,0,210,'#aaf6ff','#7594ff'))
    text('0'+(i+1),897+i*147,746,32,'#e1ebff')
  })
  c.globalAlpha=p
  text('合计金额',848,300,52,'#dceaff',500)
  text(merge?'¥ '+Math.round(total*merge).toLocaleString('en-US'):'···',841,447,116,'white',700)
  c.restore()
}
export function projector(){
  const content=document.createElement('canvas')
  content.width=1920;content.height=1080
  const c=content.getContext('2d',{alpha:false})
  c.scale(1.2,1.2)
  const tex=new T.CanvasTexture(content)
  tex.generateMipmaps=false;tex.minFilter=T.LinearFilter;tex.colorSpace=T.SRGBColorSpace
  const lens=new T.PerspectiveCamera(36,1,1,5000),geo=new T.PlaneGeometry()
  const screen=new T.Mesh(geo,new T.MeshBasicMaterial({map:tex,transparent:true}))
  const rim=(color,width,height,z)=>{
    const edge=new T.Mesh(geo,new T.MeshBasicMaterial({color,transparent:true}))
    edge.scale.set(width,height,1);edge.position.z=z;edge.renderOrder=z
    screen.add(edge)
  }
  rim(0xaec6ff,1.028,1.049,-4)
  rim(0x14203d,1.022,1.038,-2)
  // Reflect the bright lower portion on the studio floor, fading towards the camera.
  const glass=geo.clone()
  glass.setAttribute('color',new T.Float32BufferAttribute([1,1,1,.29,1,1,1,.29,1,1,1,0,1,1,1,0],4))
  glass.setAttribute('uv',new T.Float32BufferAttribute([0,0,1,0,0,.42,1,.42],2))
  const reflection=new T.Mesh(glass,new T.MeshBasicMaterial({map:tex,vertexColors:true,transparent:true}))
  reflection.position.y=-.78;reflection.scale.y=.42;screen.add(reflection)
  let asset,prior,lastMonitor,lastFrame
  function project(renderer,t,w,h,{show,focus,data},monitor){
    if(!monitor)lastMonitor=undefined
    if(!show&&!monitor)return
    const moving=asset?.videoWidth
    const card=typeof data==='object'
    const frame=card?(data.lesson?'platform':'opening')+Math.floor(data.seconds*24):asset?(moving?asset.currentTime:asset):data>2.68?'total':data||Math.floor(t*30)
    if(frame!==prior){
      prior=frame
      if(card)paintOpening(c,data)
      else if(asset){
        const width=moving||asset.width,height=asset.videoHeight||asset.height
        const scale=min(1600/width,900/height)
        c.fillStyle='#0b1029';c.fillRect(0,0,1600,900)
        c.drawImage(asset,(1600-width*scale)/2,(900-height*scale)/2,width*scale,height*scale)
      }else paint(c,t,data)
      tex.needsUpdate=true
    }
    if(monitor&&(monitor!==lastMonitor||frame!==lastFrame)){
      monitor.drawImage(content,0,0);lastMonitor=monitor;lastFrame=frame
    }
    if(!show)return
    const wide=w>=h
    lens.aspect=w/h;lens.position.z=h/2/Math.tan(PI/10);lens.updateProjectionMatrix()
    const span=min(w*(wide?.555+.144*focus:.855+.086*focus),h*(wide?1.28:.612))
    screen.scale.set(span,span*9/16,1)
    screen.position.set(w*(wide?.154-.06*focus+.6*(1-show):0),h*(wide?.047+.004*focus:.26-.033*focus+.44*(1-show)),-135*(1-show))
    screen.rotation.y=wide?-.155*(1-focus)-.23*(1-show):0
    reflection.visible=wide
    const opacity=fade(show,wide?.21:.68,.97)
    screen.traverse(mesh=>{mesh.material.opacity=opacity})
    renderer.render(screen,lens)
  }
  return {project,replace(next){if(asset?.src){asset.pause();asset.remove?.();if(asset.src.startsWith('blob:'))URL.revokeObjectURL(asset.src)}else asset?.close();asset=next;prior=lastMonitor=undefined}}
}
