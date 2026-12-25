// Low-frequency flow bends thin bands of light around a translucent volume.
// The shader runs only on the orb, leaving the rest of the window translucent.
const vertex = `#version 300 es
out vec2 p;
void main() {
  vec2 uv=vec2((gl_VertexID << 1) & 2, gl_VertexID & 2);
  gl_Position=vec4(2.*uv-1.,0.,1.);
  p=(2.*uv-1.)*1.75;
}`;
const fragment = `#version 300 es
precision highp float;
in vec2 p;
out vec4 colour;
uniform vec4 motion;
uniform vec2 gaze;

mat2 rot(float a){float c=cos(a),s=sin(a);return mat2(c,-s,s,c);}
float gauss(float d,float k){return exp(-d*d*k);}
vec3 tint(float x){
 vec3 cool=vec3(.015,.69,1.25),blue=vec3(.12,.13,1.);
 vec3 vio=vec3(.74,.08,1.32);
 return mix(mix(cool,blue,smoothstep(-.86,.1,x)),vio,smoothstep(.09,.87,x));
}
void main(){
 float t=motion.x,e=motion.y,think=motion.z,talk=motion.w;
 vec2 q=p-gaze*.025;
 float r=length(q);
 if (r>1.74){colour=vec4(0.);return;}
 float a=atan(q.y,q.x);
 vec2 v=rot(.14*sin(t*.37))*q;
 float z=sqrt(max(0.,1.-r*r));
 vec3 n=vec3(v,z);
 float angle=a+.19*sin(t*.61);
 vec3 base=tint(cos(angle+.27));
 vec3 col=base*(.085*gauss(r-.86,5.)+.17*gauss(r-.98,38.));
 float bend=.073*sin(3.*angle-t*1.6)+.054*sin(5.*angle+t*.89)+.03*sin(2.*angle+t*1.9);
 float ring=r-.95-bend*(.66+e*.75);
 col+=base*(.38*gauss(ring,1600.)+.45*gauss(ring,63000.)+.1*gauss(ring,70.));
 float plasma=0.;
 for(int i=0;i<5;i++){
  float h=float(i);
  float speed=.44+h*.071;
  float turn=t*speed+h*1.257;
  float lag=sin(2.*angle+h*1.34+turn)*.13+cos(angle*3.-t*.83+h)*.086;
  float twist=angle+h*1.39+(.25+.3*e)*sin(2.*angle-t*.57);
  float radius=.79+.074*sin(angle*5.+turn)+lag+(.045+e*.05)*sin(7.*twist+t);
  float d=r-radius;
  float hot=pow(.5+.5*cos(twist*2.+turn),2.);
  float filaments=sin(158.*d+6.*sin(twist*3.+t)+2.*cos(7.*angle-t*2.1));
  float light=.06*gauss(d,43.)+.13*gauss(d,172.)*(.36+.64*filaments*filaments)+.26*gauss(d,2400.)+.44*gauss(d,52000.);
  vec3 hue=tint(cos(twist+.35*sin(turn))*.6+.4*cos(angle));
  col+=hue*light*(.32+hot*1.86);
  plasma+=gauss(d,1800.)*hot;
 }
 col+=vec3(.68,.88,1.)*plasma*.4;
 // Rotating caustics over a sphere. Curved highlights cross the far side
 // at a different speed from the near side.
 if(r<1.){
  vec3 w=n;
  w.xz=rot(.5*t+gaze.x*.3)*w.xz;
  w.yz=rot(t*.29+gaze.y*.2)*w.yz;
  float f=w.x+w.z*.35;
  f+=.23*sin(w.y*4.+t)+.11*cos(w.z*6.-t*1.4)+.055*sin(w.x*11.+t*.62);
  float frequency=8.+e*3.;
  float stream=abs(sin(f*frequency+t*.8));
  float fine=pow(.5+.5*cos(f*135.+sin(t*1.4)),6.);
  col+=mix(base,vec3(.06,.35,1.),.4)*(.028+.12*gauss(stream,12.)+.058*fine)*smoothstep(0.,.23,z);
  col+=vec3(.1,.34,.89)*.16*gauss(r-.66,23.);
 }
 float pulse=.5+.5*sin(t*2.7);
 float lens=pow(max(0.,1.-r),3.);
 col+=vec3(.025,.25,.97)*lens*(.29+.24*pulse+e*.9);
 col+=base*gauss(r-.36-.15*pulse,86.)*.13*e;
 // Traveling bright knots and an oblique arc around the outer surface.
 for(int i=0;i<3;i++){
   float m=float(i);
   vec2 u=rot(.5+.75*m+.26*sin(t*.48+m))*q;
   u.y/=.55+.17*sin(t*.61+m*1.7);
   float phi=atan(u.y,u.x);
   float orbit=length(u)-(1.12+.12*m);
   float head=phi-t*(.95+.12*m)-m*2.09;
   float beam=pow(.5+.5*cos(head),7.);
   float visible=smoothstep(.81,1.04,r)+.12;
   vec3 ice=mix(tint(cos(angle)),vec3(.65,.94,1.),beam*.6);
   col+=visible*ice*(gauss(orbit,25000.)*(beam*1.95+.1)+gauss(orbit,480.)*beam*.38);
   col+=ice*(gauss(orbit,1500.)*pow(.5+.5*cos(head),750.)*2.);
 }
 col=mix(col,col.bgr*.52+vec3(.13,.2,.59)*length(col),.32*think);
 col.g+=col.b*talk*.14;
 col*=1.+e*.32;
 col=1.-exp(-col*1.46);
 float mask=1.-smoothstep(1.4,1.74,r);
 colour=vec4(col*mask,max(max(col.r,col.g),col.b)*mask);
}`;

export function makePlasma(canvas: HTMLCanvasElement) {
  const gl = canvas.getContext("webgl2", {
    alpha: true,
    antialias: false,
    depth: false,
    premultipliedAlpha: true,
    powerPreference: "low-power",
  });
  if (!gl) return null;
  const program = gl.createProgram();
  if (!program) return null;
  for (const [kind, code] of [
    [gl.VERTEX_SHADER, vertex],
    [gl.FRAGMENT_SHADER, fragment],
  ] as const) {
    const shader = gl.createShader(kind);
    if (!shader) return null;
    gl.shaderSource(shader, code);
    gl.compileShader(shader);
    if (!gl.getShaderParameter(shader, gl.COMPILE_STATUS)) {
      console.warn("Voice shader", gl.getShaderInfoLog(shader));
      gl.deleteShader(shader);
      gl.deleteProgram(program);
      return null;
    }
    gl.attachShader(program, shader);
    gl.deleteShader(shader);
  }
  gl.linkProgram(program);
  if (!gl.getProgramParameter(program, gl.LINK_STATUS)) {
    gl.deleteProgram(program);
    return null;
  }
  gl.useProgram(program);
  const motion = gl.getUniformLocation(program, "motion"),
    gaze = gl.getUniformLocation(program, "gaze");
  return {
    render(
      time: number,
      level: number,
      thinking: number,
      talking: number,
      x: number,
      y: number,
    ) {
      gl.viewport(0, 0, canvas.width, canvas.height);
      gl.uniform4f(motion, time, level, thinking, talking);
      gl.uniform2f(gaze, x, y);
      gl.drawArrays(gl.TRIANGLES, 0, 3);
    },
    dispose() {
      gl.deleteProgram(program);
    },
  };
}
