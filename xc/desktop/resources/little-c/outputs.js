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
    let url
    loading=true
    try{
      const file=await choose(),type=types.find(mime=>mime===file?.type)
      if(!type)return file?'请选择 PNG、JPEG、WebP、MP4 或 WebM':'已取消选择'
      if(type.startsWith('video/')){
        const video=document.createElement('video')
        video.loop=video.muted=video.playsInline=true
        url=URL.createObjectURL(new Blob([file],{type}))
        video.src=url
        await video.play()
        if(!video.videoWidth)throw new Error('missing picture')
        board.replace(video)
      }else board.replace(await createImageBitmap(file))
      cues.select('present')
      return '已载入本地素材，切至产品讲解'
    }catch{
      if(url)URL.revokeObjectURL(url)
      return '素材未载入，请检查格式和读取权限'
    }finally{loading=false}
  }
  async function play(url, shot='present'){
    if(shot==='full'){
      const layer=document.getElementById('scene')
      const video=document.createElement('video')
      video.src=url;video.playsInline=true;video.loop=false;video.muted=false
      try{
        await video.play()
        if(!video.videoWidth)throw new Error('missing picture')
        layer.appendChild(video)
        for(const old of layer.querySelectorAll('video'))if(old!==video){old.pause();old.remove()}
        cues.select('auto')
        requestAnimationFrame(()=>layer.classList.add('on'))
        return video
      }catch(error){video.pause();video.remove();throw error}
    }
    board.replace()
    const video=document.createElement('video')
    video.src=url;video.playsInline=true;video.loop=false;video.muted=false
    video.style.cssText='position:fixed;left:-9999px;top:-9999px;width:1px;height:1px'
    document.body.appendChild(video)
    try{
      await video.play()
      if(!video.videoWidth)throw new Error('missing picture')
      board.replace(video)
      cues.select(shot)
      return video
    }catch(error){video.pause();video.remove();throw error}
  }
  function clearVideo(){
    board.replace()
    const layer=document.getElementById('scene')
    if(!layer)return
    layer.classList.remove('on')
    for(const video of layer.querySelectorAll('video'))video.dataset.closing='1'
    setTimeout(()=>{
      for(const video of layer.querySelectorAll('video[data-closing="1"]')){video.pause();video.remove()}
    },650)
  }
  return {direct,play,clearVideo,stop:cues.stop,sample:cues.sample,source,project:(...args)=>board.project(...args,source('product'))}
}
