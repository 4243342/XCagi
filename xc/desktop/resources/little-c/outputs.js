import { direction } from './shots.mjs'
import { projector } from './screen.js'

const types=['image/png','image/jpeg','image/webp','video/mp4','video/webm']
function choose(){
  const input=document.createElement('input')
  input.type='file';input.accept=types.join(',')
  return new Promise(resolve=>{
    input.oncancel=()=>resolve()
    input.onchange=()=>resolve(input.files[0])
    input.showPicker()
  })
}
export function outputs(){
  const cues=direction(),board=projector(),outputs=new Map()
  const source=id=>{
    const feed=outputs.get(id)
    if(!feed?.win.closed)return feed?.ctx
    outputs.delete(id)
  }
  let loading=false
  window.addEventListener('pagehide',()=>{
    for(const {win} of outputs.values())win.close()
    board.replace()
  },{once:true})
  async function direct(id){
    if(['solo','present','demo','auto'].includes(id)){cues.select(id);return '镜头已切换'}
    if(id==='host'||id==='product'){
      const portrait=id==='host',name=portrait?'小C副屏':'产品主屏'
      if(source(id)){outputs.get(id).win.focus();return '已打开'+name}
      const win=window.open('about:blank','xc-'+id,'popup,'+(portrait?'width=405,height=720':'width=960,height=540'))
      if(!win)return '请允许弹出窗口后重试'
      const doc=win.document,canvas=doc.createElement('canvas')
      doc.title=name
      doc.body.style.cssText='background:#080d22;margin:0;overflow:hidden;display:grid;place-items:center;height:100vh'
      canvas.width=portrait?1080:1920;canvas.height=portrait?1920:1080
      canvas.style.cssText='max-width:100vw;max-height:100vh;object-fit:contain'
      doc.body.appendChild(canvas)
      outputs.set(id,{win,ctx:canvas.getContext('2d')})
      return '已打开'+name
    }
    if(loading)return '请先完成素材选择'
    if(id==='reset'){board.replace();return '已恢复示例数据'}
    if(id!=='load')return '未知导播指令'
    loading=true
    let url
    try{
      const file=await choose()
      if(!file)return '已取消选择'
      const type=types.find(mime=>mime===file.type)
      if(!type)return '请选择 PNG、JPEG、WebP、MP4 或 WebM'
      const video=type.startsWith('video/'),next=video?document.createElement('video'):new Image()
      next.src=url=URL.createObjectURL(file.slice(0,file.size,type))
      if(video){
        next.loop=next.muted=next.playsInline=true
        await next.play()
        if(!next.videoWidth)throw new Error('missing picture')
      }else await next.decode()
      board.replace(next);cues.select('present')
      return '已载入本地素材，切至产品讲解'
    }catch{
      if(url)URL.revokeObjectURL(url)
      return '素材未载入，请检查格式和读取权限'
    }finally{loading=false}
  }
  return {direct,stop:cues.stop,sample:cues.sample,source,project:(...args)=>board.project(...args,source('product'))}
}
