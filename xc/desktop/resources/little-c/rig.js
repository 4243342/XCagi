import { splitHair } from './hair.js'
import * as T from '../../node_modules/three/build/three.module.js'
import { facePainter } from './face.js'

const { sin, cos, exp, PI } = Math
const ramp = (a,b,t) => T.MathUtils.smoothstep(t,a,b)
const bump = (x,w) => exp(-((x/w)**2))


// Bind the drawing to a relief surface. The neck, clavicles and wrist have
// gradual joint weights; the eyes and mouth stay rigid relative to the skull.
function skin(map, w, h, bones, weight, depth, joint, ox=0, oy=0) {
  const geo = new T.PlaneGeometry(w,h,Math.ceil(w/12),Math.ceil(h/12))
  const p = geo.attributes.position, ids = [], weights = []
  for (let i=0; i<p.count; i++) {
    const x=ox+p.getX(i)+w/2, y=oy+h/2-p.getY(i)
    p.setXYZ(i,x,-y,depth(x,y))
    ids.push(0,1,bones[2]?2:0,bones[3]?3:0)
    weights.push(...weight(x,y))
  }
  geo.setAttribute('skinIndex',new T.Uint16BufferAttribute(ids,4))
  geo.setAttribute('skinWeight',new T.Float32BufferAttribute(weights,4))
  map.colorSpace = T.SRGBColorSpace
  const mesh = new T.SkinnedMesh(geo,new T.MeshBasicMaterial({
    map, transparent:true, depthWrite:false, side:T.DoubleSide, forceSinglePass:true,
  }))
  mesh.frustumCulled = false
  if (!joint) mesh.add(bones[0])
  mesh.bind(joint||new T.Skeleton(bones))
  return mesh
}
function bone(parent,x,y,z=0) {
  const b = new T.Bone()
  b.position.set(x,-y,z)
  parent?.add(b)
  return b
}

// Store flexion bases once. The GPU combines them before skinning.
function morph(mesh, basis) {
  const g=mesh.geometry, p=g.attributes.position, buffers=[]
  for(let i=0;i<p.count;i++){
    const modes=basis(p.getX(i),-p.getY(i))
    modes.forEach((delta,j)=>(buffers[j]??=[]).push(...delta))
  }
  g.morphTargetsRelative=true
  g.morphAttributes.position=buffers.map(b=>new T.Float32BufferAttribute(b,3))
  mesh.updateMorphTargets()
  return mesh.morphTargetInfluences
}

export async function makeHost(canvas,studio) {
  const renderer = new T.WebGLRenderer({ canvas, alpha:true, antialias:true })
  const scene = new T.Scene(), camera = new T.OrthographicCamera(0,1,1,0,1,5000)
  renderer.setClearColor(0,0)
  renderer.autoClear=false
  camera.position.z=2200
  const loader = new T.TextureLoader()
  const [art,wave,offer] = await Promise.all(['host','wave','offer'].map(key=>loader.loadAsync('./little-c/'+key+'.png')))
  const hair=splitHair(art.image)
  art.image=hair.base
  const face = facePainter(hair.base), texture = new T.CanvasTexture(face.canvas)
  texture.generateMipmaps = false
  texture.minFilter = T.LinearFilter
  const body=bone(null,534,1220), head=bone(body,15,-608,60)
  const locks=bone(body,46,-495), ribbon=bone(head,-238,-160,-62)
  texture.colorSpace=T.SRGBColorSpace
  const bones=[body,head,locks,ribbon]
  const weight=(x,y)=>{
    const hair = ramp(680,1130,y) * ramp(285,470,Math.abs(x-568))
    const skull = (1-ramp(585,790,y))*(1-hair)
    const bow = skull*(1-ramp(220,360,x))*ramp(291,458,y)
    return [1-skull-hair,skull-bow,hair,bow]
  }
  const depth=(x,y)=>230*bump(x-601,343)*bump(y-367,309)+105*bump(x-554,395)*bump(y-1000,371)
  const model=skin(art,1086,1448,bones,weight,depth)
  // Separate meshes share the skull and shoulder skeleton. Secondary
  // deformation is applied before skinning so roots cannot drift in a turn.
  for(const lock of hair.locks){
    const {map,x,y,w,h,dir}=lock
    const mesh=skin(map,w,h,bones,weight,depth,model.skeleton,x,y)
    mesh.renderOrder=1
    lock.weights=morph(mesh,(_,v)=>{
      const u=(v-y)/h, q=ramp(.08,.96,dir<0?1-u:u)
      const r=lock.name==='curl'?ramp(.33,1,u):q
      return [[q,0,q*.31],[2*(r-q),q,0],[4*q*(1-q),0,0]]
    })
    scene.add(mesh)
  }
  // Update only the animated face. Keep the original full portrait GPU-resident.
  const expression=new T.Vector4(), posture=new T.Vector4()
  model.material.onBeforeCompile=shader=>{
    shader.uniforms.expression={value:expression}
    shader.uniforms.posture={value:posture}
    shader.vertexShader='uniform vec4 expression, posture;\n'+shader.vertexShader.replace('#include <begin_vertex>',`
      #include <begin_vertex>
      vec2 xy=position.xy*vec2(1.,-1.);
      vec2 brow=(xy-vec2(602.,343.))/vec2(66.,32.);
      vec2 farBrow=(xy-vec2(752.,390.))/vec2(30.,26.);
      vec2 jaw=(xy-vec2(646.,582.))/vec2(90.,50.);
      vec2 jewel=(xy-vec2(464.,535.))/vec2(21.,35.);
      transformed.y+=expression.x*exp(-dot(brow,brow))+expression.y*exp(-dot(farBrow,farBrow))-expression.z*exp(-dot(jaw,jaw));
      transformed.x+=expression.w*exp(-dot(jewel,jewel));
      vec2 nearEye=(xy-vec2(578.,391.))/vec2(59.,26.);
      vec2 farEye=(xy-vec2(741.,436.))/vec2(39.,24.);
      transformed.y-=posture.x*(nearEye.y*exp(-dot(nearEye,nearEye))+.82*farEye.y*exp(-dot(farEye,farEye)));
      vec2 shoulder=(xy-vec2(358.,830.))/vec2(202.,128.);
      vec2 farArm=(xy-vec2(817.,835.))/vec2(106.,116.);
      transformed.y+=posture.y*exp(-dot(shoulder,shoulder))+posture.z*exp(-dot(farArm,farArm));
      vec2 zip=(xy-vec2(604.,694.))/vec2(24.,39.);
      transformed.x+=posture.w*exp(-dot(zip,zip));
    `)
    shader.uniforms.faceMap={value:texture}
    shader.fragmentShader='uniform sampler2D faceMap;\n'+shader.fragmentShader.replace('#include <map_fragment>',`
      vec2 fc = (vMapUv * vec2(1086.,1448.) - vec2(492.,852.))/vec2(328.,270.);
      vec4 original = texture2D(map,vMapUv);
      float edge = min(min(fc.x,1.-fc.x),min(fc.y,1.-fc.y));
      diffuseColor *= mix(original, texture2D(faceMap,fc),smoothstep(0.,.035,edge));
    `)
  }
  scene.add(model)
  wave.colorSpace=T.SRGBColorSpace
  const elbow=bone(null,200,783), wrist=bone(elbow,13,-490)
  const arm=skin(wave,434,868,[elbow,wrist],
    (_,y)=>{const f=ramp(265,341,y);return [f,1-f,0,0]},
    (x,y)=>42*bump(x-205,85)*bump(y-492,417))
  arm.renderOrder=2
  const fingers=morph(arm,(x,y)=>{
    const f=(1-ramp(40,248,y))*(1+.24*sin(.034*(x-214)))
    return [[(214-x)*f,0,0],[0,-29*f,44*f]]
  })
  // The sleeve terminates at the elbow. Scale about this joint, not the image origin.
  const hinge=new T.Group(),socket=new T.Vector3()
  hinge.scale.setScalar(1.22)
  wrist.scale.setScalar(1.058)
  arm.position.set(-200,783,0)
  hinge.add(arm)
  scene.add(hinge)
  // The far elbow belongs behind the torso. Let the wrist settle after the forearm.
  const joint=bone(null,94,258),palm=bone(joint,498,-35)
  const forearm=skin(offer,880,440,[joint,palm],x=>{
    const v=ramp(539,635,x);return [1-v,v,0,0]
  },(x,y)=>45*bump(y-256,93)*bump(x-291,328))
  palm.scale.setScalar(1.14)
  forearm.renderOrder=-1
  scene.add(forearm)
  function resize() {
    const w=canvas.clientWidth, h=canvas.clientHeight
    renderer.setPixelRatio(Math.min(2,devicePixelRatio))
    renderer.setSize(w,h,false)
  }
  function frame(height,top,anchor,zoom) {
    const width=height*canvas.width/canvas.height
    camera.left=534-width*anchor
    camera.right=camera.left+width
    camera.top=top
    camera.bottom=top-height
    camera.zoom=zoom
    camera.position.y=(top-height/2+360)*(1-1/zoom)
    camera.updateProjectionMatrix()
    renderer.render(scene,camera)
  }
  resize()
  new ResizeObserver(resize).observe(canvas)
  let roll, velocity=0, last=0, voice=0, rhythm=0,sway=0,neck=0
  return function draw(t,pose,open,round,act,zoom,air,{show,focus,turn,data,invite},w,h,sky) {
    const dt=Math.min(.08,Math.max(0,t-last))
    if(t<last){roll=undefined;velocity=voice=rhythm=sway=neck=0}
    last=t
    const {beat,bow,chin,think,tilt,wink,smile,lift,blink,glance,accent,handTime:u}=pose
    voice=T.MathUtils.damp(voice,open,11,dt)
    rhythm=T.MathUtils.damp(rhythm,voice,3,dt)
    const stress=voice-rhythm
    const gaze=2.9*glance+8.7*act.aimX+.5*sin(2*t)
    const joy=act.warmth,guide=turn*(1-bow)*(1-lift)
    face.paint({ blink,wink,joy,open,round,gaze,glance,chin,act })
    const brow=3.8*glance+2*stress-2.5*blink+1.5*joy+act.arch
    expression.set(brow-4*wink+6*act.curious,brow*.84+2.4*tilt-2.9*act.curious,5.5*open,-6*velocity+1.4*sin(t*3))
    texture.needsUpdate=true
    const breath=sin(t*1.68-.4+.27*sin(.44*t))
    const shift=13*sin(.79*t)+5*sin(1.49*t)+lift*16-18*think+10*tilt+act.head*11
    sway=T.MathUtils.damp(sway,shift,5,dt)
    neck=T.MathUtils.damp(neck,act.dip,11,dt)
    const rise=breath*3+act.shrug
    posture.set(14*act.wide-4*act.focus,rise+lift*9+.23*sway,rise*.76-.21*sway,-velocity*3+.06*sway)
    body.position.set(534+sway+bow*9,-1220+breath*4-bow*8+7*rhythm+act.shrug*.45,0)
    body.rotation.set(bow*.17,.04*sin(t*.82)*(1-bow)+.019*lift+.145*guide,.00095*sway-tilt*.031+lift*.016+.031*think)
    const target=.041+.027*sin(t*1.15)+.015*sin(t*2.48)+.131*think-.126*tilt+.036*lift-.056*accent+.038*smile+.021*chin+act.roll
    roll??=target
    head.rotation.set(.022*cos(t*1.6)+neck+.113*beat+.111*chin-.081*think-(w<h?.09:.025)*guide-.042*stress+.016*voice,
      -.064+.16*act.head+.041*sin(t*.94)*(1-chin)-.113*think+.077*lift+.047*tilt,target,'ZXY')
    head.position.y=608-10*beat-7*chin+2*breath+8*stress-48*neck
    for(let s=dt;s>0;s-=1/120){
      const step=Math.min(s,1/120)
      velocity+=step*((target-roll)*101-12*velocity)
      roll+=velocity*step
    }
    for(const lock of hair.locks)lock.update(air?.time??t,air?.dt??dt,3.3*(target-roll)+.47*velocity+.33*(act.aimX-act.head),chin+neck,air?.wind)
    locks.rotation.x=-.094*bow
    ribbon.rotation.x=-.09*chin
    locks.rotation.z=.024*sin(t*1.29)+.49*(roll-target)
    ribbon.rotation.z=.06*sin(t*2.1)+.79*(roll-target)+.061*beat-.021*act.shrug/8
    arm.visible=lift>0
    if (arm.visible) {
      const phase=(u-.76)*7.43
      const follow=ramp(.36,.97,lift)
      const narrow=canvas.clientWidth<canvas.clientHeight
      socket.set(-228-(narrow?32:60)*lift,-198+219*lift+rise,290)
      hinge.position.copy(body.localToWorld(socket))
      const swing=(narrow?.15:.206)*sin(phase-.45)+.034*sin(2*phase)
      fingers[0]=.25-.16*lift+.04*sin(phase+.5)
      fingers[1]=1-.77*lift+.19*cos(phase)
      const pitch=Math.acos(-.64+1.606*lift)
      elbow.rotation.set(pitch,.12*cos(phase*.46),(.034+.049*sin(phase))*follow+.19*sin(PI*lift),'ZXY')
      wrist.rotation.set(-.82*(1-lift)+.095*cos(phase)*follow,.21*cos(phase-.8),swing*follow+.17*sin(PI*lift),'ZXY')
    }
    const present=invite*(1-lift)*(1-chin)
    forearm.visible=present>0
    function offerTo(upright){
      socket.set(292+(upright?-5:16)*present,-177+(upright?305:164)*present+rise,-68)
      joint.position.copy(body.localToWorld(socket))
      const retract=upright?1.18*sin(PI*present):.36*(1-present)
      joint.rotation.set(0,.22+retract,-1.55+(upright?2.71:1.72)*present+.029*sin(t*3.1),'YZX')
      palm.rotation.z=-.25*(1-present)+(.018-(upright?.24:0)+.041*sin(3*t-.7))*present
    }
    const side=studio.source('host')
    if(side){
      renderer.clear()
      camera.position.x=-36*lift
      if(forearm.visible)offerTo(true)
      frame(1490+730*present,173+730*present,.5-(.045+.07*present)*9*h/(16*w),zoom)
      const width=canvas.height*9/16
      for(const layer of [sky,canvas])side.drawImage(layer,(canvas.width-width)/2,0,width,canvas.height,0,0,1080,1920)
    }
    renderer.clear()
    studio.project(renderer,t,w,h,{show,focus,data})
    renderer.clearDepth()
    const wide=w>=h
    if(forearm.visible)offerTo(!wide)
    camera.position.x=wide?0:-36*lift
    if(wide)frame(1220+310*show+330*focus,96+103*show+303*focus,.636-.468*show-.063*focus,zoom)
    else frame(1490+718*show+200*focus,173+718*show+200*focus,.455-.023*show-.015*focus-.063*present,zoom)
  }
}
