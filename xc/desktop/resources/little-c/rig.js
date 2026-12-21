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
  const hair=splitHair(art.image),face=facePainter(hair.base)
  art.image=hair.base
  const texture = new T.CanvasTexture(face.canvas)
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
  // Recess the orbits and project the bridge, cheeks and chin in skull space.
  const depth=(x,y)=>{
    const surface=(cx,cy,rx,ry)=>bump(x-cx,rx)*bump(y-cy,ry)
    const base=230*surface(601,367,343,309)+105*surface(554,1000,395,371)
    if(y<220||y>740||x<360||x>940)return base
    return base+34*surface(649,494,122,107)+27*surface(693,463,27,34)
      +12*surface(681,432,32,59)+15*surface(592,446,68,45)+12*surface(728,475,49,36)
      -14*surface(578,391,65,31)-10*surface(739,436,41,30)+16*surface(641,573,66,46)
  }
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
  const expression=new T.Vector4(), posture=new T.Vector4(), cheeks=new T.Vector2()
  model.material.onBeforeCompile=shader=>{
    shader.uniforms.expression={value:expression}
    shader.uniforms.posture={value:posture}
    shader.uniforms.cheeks={value:cheeks}
    shader.vertexShader='uniform vec4 expression, posture; uniform vec2 cheeks;\n'+shader.vertexShader.replace('#include <begin_vertex>',`
      #include <begin_vertex>
      vec2 xy=position.xy*vec2(1.,-1.);
      vec2 brow=(xy-vec2(602.,343.))/vec2(66.,32.);
      vec2 farBrow=(xy-vec2(752.,390.))/vec2(30.,26.);
      vec2 jaw=(xy-vec2(646.,582.))/vec2(90.,50.);
      vec2 jewel=(xy-vec2(464.,535.))/vec2(21.,35.);
      vec2 cheek=(xy-vec2(579.,427.))/vec2(65.,30.);
      vec2 farCheek=(xy-vec2(733.,464.))/vec2(44.,23.);
      transformed.y+=cheeks.x*exp(-dot(cheek,cheek))+cheeks.y*exp(-dot(farCheek,farCheek));
      transformed.y+=expression.x*exp(-dot(brow,brow))+expression.y*exp(-dot(farBrow,farBrow));
      transformed.xyz-=vec3(.27,1.,.68)*expression.z*exp(-dot(jaw,jaw));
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
  let roll, velocity=0, last=0, voice=0, rhythm=0,sway=0,neck=0,turning=0
  return function draw(t,pose,open,round,act,zoom,air,{show,focus,turn,data,invite},w,h,sky) {
    const dt=Math.min(.08,Math.max(0,t-last))
    if(t<last||t-last>.35){roll=undefined;velocity=voice=rhythm=sway=neck=turning=0}
    last=t
    const {beat,bow,chin,think,tilt,wink,smile,lift,blink,glance,accent,handTime:u}=pose
    voice=T.MathUtils.damp(voice,open,7.2,dt)
    rhythm=T.MathUtils.damp(rhythm,voice,3,dt)
    const stress=voice-rhythm
    const gaze=(2.1*glance+8.4*act.aimX-3.6*turning-.4*sin(t*.92))*(1-.72*chin)
    const joy=act.warmth,guide=turn*(1-bow)*(1-lift)
    const liftCheek=(3.6*joy+1.8*act.blush)*(1-.75*blink)
    cheeks.set(liftCheek+1.7*wink,.78*liftCheek)
    face.paint({ blink,wink,joy,open,round,gaze,glance,chin,act })
    const brow=2.7*glance+1.1*stress-1.6*blink+1.45*joy+.78*act.arch
    expression.set(brow-4*wink+6*act.curious,brow*.84+2.4*tilt-2.9*act.curious,2.8*open+3.2*voice,-5*velocity+.85*sin(t*2.1))
    texture.needsUpdate=true
    const breath=sin(t*1.68-.4+.27*sin(.44*t))
    const shift=(8*sin(.71*t)+3*sin(1.37*t))*(1-chin)+lift*13-12*think+8*tilt+act.head*8
    sway=T.MathUtils.damp(sway,shift,5,dt)
    neck=T.MathUtils.damp(neck,act.dip+.104*beat-.009*stress,7.6,dt)
    turning=T.MathUtils.damp(turning,act.head,6.4,dt)
    const rise=breath*3+act.shrug
    posture.set(14*act.wide-4*act.focus,rise+lift*12+.19*sway,rise*.76+invite*9-.19*sway,-velocity*3+.06*sway)
    body.position.set(534+sway+bow*5,-1220+breath*3.3-bow*15+4*rhythm+act.shrug*.35,0)
    body.rotation.set(bow*.205,.021*sin(t*.73)*(1-bow)+.023*lift+.103*guide,.00072*sway-tilt*.023+lift*.013+.023*think)
    const target=.032+(1-chin)*(.014*sin(t*1.09)+.006*sin(t*2.31)+.087*think-.088*tilt+.028*lift-.044*accent+.033*smile+act.roll)
    roll??=target
    for(let s=dt;s>0;s-=1/120){
      const step=Math.min(s,1/120)
      velocity+=step*((target-roll)*148-19*velocity)
      roll+=velocity*step
    }
    head.rotation.set(.013*cos(t*1.45)+neck+.134*chin-.058*think-(w<h?.081:.018)*guide,
      -.051+.128*turning+.019*sin(t*.92)*(1-chin)-.086*think+.052*lift+.042*tilt,roll,'ZXY')
    head.position.y=608-4*beat-9*chin+1.6*breath-40*neck
    for(const lock of hair.locks)lock.update(air?.time??t,air?.dt??dt,2.1*(target-roll)+.58*velocity+.45*(act.head-turning),chin+neck,air?.wind)
    locks.rotation.x=-.136*bow
    ribbon.rotation.x=-.09*chin
    locks.rotation.z=.016*sin(t*1.22)+.61*(roll-target)
    ribbon.rotation.z=.032*sin(t*1.74)+.91*(roll-target)+.045*beat-.018*act.shrug/8
    const present=invite*(1-lift)*(1-chin)
    arm.visible=lift>0
    forearm.visible=present>0
    function arms(narrow){
      camera.position.x=narrow?-73*lift:0
      if(arm.visible){
        // The elbow leads. Counter-rotate at the wrist so the palm never turns edge-on.
        const follow=ramp(.53,.99,lift), arc=sin(PI*lift), phase=7.4*(u-.68)+.31*sin(4*u)
        socket.set(-223-(narrow?27:69)*lift-29*arc,-279+256*lift+rise,246)
        hinge.position.copy(body.localToWorld(socket))
        const swing=(narrow?.181:.241)*sin(phase-.59)*(1-.33*ramp(1.15,1.96,u))
        fingers[0]=.235-.119*lift+.045*sin(phase+.5)*follow
        fingers[1]=.79-.61*lift+.13*cos(phase)*follow
        const pitch=1.82-1.54*lift
        elbow.rotation.set(pitch,.06+.115*arc,((narrow?.012:.043)+.055*sin(phase))*follow-.125*arc,'ZXY')
        wrist.rotation.set(.14-.73*pitch+.067*cos(phase)*follow,.15*cos(phase-.93)*follow-.105*arc,
          swing*follow+.24*arc+.043,'ZXY')
      }
      if(forearm.visible){
        socket.set(292+(narrow?-5:16)*present,-177+(narrow?305:164)*present+rise,-68)
        joint.position.copy(body.localToWorld(socket))
        const retract=narrow?1.07*sin(PI*present):.43*(1-present)
        joint.rotation.set(0,.22+retract,-1.55+(narrow?2.71:1.72)*present+.029*sin(t*3.1),'YZX')
        palm.rotation.z=-.35*(1-present)+(.038-(narrow?.32:0)+.025*sin(2.6*t-.7))*present
      }
    }
    const side=studio.source('host')
    if(side){
      renderer.clear()
      arms(true)
      frame(1490+730*present+48*lift,173+730*present+15*lift,.5-(.045+.07*present)*9*h/(16*w),zoom)
      const width=canvas.height*9/16
      for(const layer of [sky,canvas])side.drawImage(layer,(canvas.width-width)/2,0,width,canvas.height,0,0,1080,1920)
    }
    renderer.clear()
    studio.project(renderer,t,w,h,{show,focus,data})
    renderer.clearDepth()
    arms(w<h)
    if(w>=h)frame(1220+310*show+330*focus,96+103*show+303*focus,.636-.468*show-.063*focus,zoom)
    else frame(1490+718*show+200*focus+48*lift,173+718*show+200*focus+15*lift,.455-.023*show-.015*focus-.063*present,zoom)
  }
}
