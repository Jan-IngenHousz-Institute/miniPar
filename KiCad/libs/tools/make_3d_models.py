#!/usr/bin/env python3
"""Simple box-based STEP models for parts with no vendor/KiCad 3D model.

    python3 make_3d_models.py <outdir>

Writes AP214 STEP files (one coloured solid per box) in KiCad model space:
mm, Z up from the board surface, model Y = -footprint Y. Dimensions come from
the footprint fab outline and pads; heights are envelope values, see PARTS.
These are fit-check envelopes, not vendor models.
"""
import sys, os, datetime

class Step:
    def __init__(s): s.e=[]
    def add(s,txt): s.e.append(txt); return f"#{len(s.e)}"
    def pt(s,p): return s.add("CARTESIAN_POINT('',(%s))"%",".join("%.4f"%v for v in p))
    def dr(s,d): return s.add("DIRECTION('',(%s))"%",".join("%.6f"%v for v in d))
    def ax(s,o,z,x): return s.add(f"AXIS2_PLACEMENT_3D('',{s.pt(o)},{s.dr(z)},{s.dr(x)})")

def box_brep(st,lo,hi):
    V=[(hi[0] if i&1 else lo[0], hi[1] if i&2 else lo[1], hi[2] if i&4 else lo[2]) for i in range(8)]
    vp=[st.add(f"VERTEX_POINT('',{st.pt(v)})") for v in V]
    edges={}
    def edge(a,b):
        if (a,b) in edges: return edges[(a,b)],".T."
        if (b,a) in edges: return edges[(b,a)],".F."
        d=[V[b][k]-V[a][k] for k in range(3)]; L=sum(x*x for x in d)**.5
        vec=st.add("VECTOR('',%s,%.4f)"%(st.dr([x/L for x in d]),L))
        line=st.add(f"LINE('',{st.pt(V[a])},{vec})")
        edges[(a,b)]=st.add(f"EDGE_CURVE('',{vp[a]},{vp[b]},{line},.T.)"); return edges[(a,b)],".T."
    # faces: (outward normal, ref dir, 4 vertex ids counter-clockwise seen from outside)
    F=[((0,0,-1),(1,0,0),(0,2,3,1)),((0,0,1),(1,0,0),(4,5,7,6)),
       ((0,-1,0),(1,0,0),(0,1,5,4)),((0,1,0),(1,0,0),(2,6,7,3)),
       ((-1,0,0),(0,1,0),(0,4,6,2)),((1,0,0),(0,1,0),(1,3,7,5))]
    faces=[]
    for n,x,q in F:
        oes=[]
        for i in range(4):
            e,sense=edge(q[i],q[(i+1)%4]); oes.append(st.add(f"ORIENTED_EDGE('',*,*,{e},{sense})"))
        loop=st.add("EDGE_LOOP('',(%s))"%",".join(oes))
        bound=st.add(f"FACE_OUTER_BOUND('',{loop},.T.)")
        plane=st.add(f"PLANE('',{st.ax(V[q[0]],n,x)})")
        faces.append(st.add(f"ADVANCED_FACE('',({bound}),{plane},.T.)"))
    shell=st.add("CLOSED_SHELL('',(%s))"%",".join(faces))
    return st.add(f"MANIFOLD_SOLID_BREP('',{shell})")

def write_step(path,name,boxes):
    st=Step()
    app=st.add("APPLICATION_CONTEXT('core data for automotive mechanical design processes')")
    st.add(f"APPLICATION_PROTOCOL_DEFINITION('international standard','automotive_design',2000,{app})")
    pc=st.add(f"PRODUCT_CONTEXT('',{app},'mechanical')")
    prod=st.add(f"PRODUCT('{name}','{name}','',({pc}))")
    pdf=st.add(f"PRODUCT_DEFINITION_FORMATION('','',{prod})")
    pdc=st.add(f"PRODUCT_DEFINITION_CONTEXT('part definition',{app},'design')")
    pd=st.add(f"PRODUCT_DEFINITION('design','',{pdf},{pdc})")
    pds=st.add(f"PRODUCT_DEFINITION_SHAPE('','',{pd})")
    ln=st.add("( LENGTH_UNIT() NAMED_UNIT(*) SI_UNIT(.MILLI.,.METRE.) )")
    an=st.add("( NAMED_UNIT(*) PLANE_ANGLE_UNIT() SI_UNIT($,.RADIAN.) )")
    sa=st.add("( NAMED_UNIT(*) SI_UNIT($,.STERADIAN.) SOLID_ANGLE_UNIT() )")
    unc=st.add(f"UNCERTAINTY_MEASURE_WITH_UNIT(LENGTH_MEASURE(1.E-07),{ln},'distance_accuracy_value','confusion accuracy')")
    ctx=st.add(f"( GEOMETRIC_REPRESENTATION_CONTEXT(3) GLOBAL_UNCERTAINTY_ASSIGNED_CONTEXT(({unc})) GLOBAL_UNIT_ASSIGNED_CONTEXT(({ln},{an},{sa})) REPRESENTATION_CONTEXT('Context #1','3D Context with UNIT and UNCERTAINTY') )")
    origin=st.ax((0,0,0),(0,0,1),(1,0,0))
    solids=[]; styled=[]
    for lo,hi,rgb in boxes:
        s=box_brep(st,lo,hi); solids.append(s)
        col=st.add("COLOUR_RGB('',%.3f,%.3f,%.3f)"%rgb)
        fill=st.add(f"FILL_AREA_STYLE('',({st.add(f'FILL_AREA_STYLE_COLOUR({chr(39)}{chr(39)},{col})')}))")
        sss=st.add(f"SURFACE_SIDE_STYLE('',({st.add(f'SURFACE_STYLE_FILL_AREA({fill})')}))")
        psa=st.add(f"PRESENTATION_STYLE_ASSIGNMENT(({st.add(f'SURFACE_STYLE_USAGE(.BOTH.,{sss})')}))")
        styled.append(st.add(f"STYLED_ITEM('color',({psa}),{s})"))
    rep=st.add("ADVANCED_BREP_SHAPE_REPRESENTATION('%s',(%s),%s)"%(name,",".join([origin]+solids),ctx))
    st.add(f"SHAPE_DEFINITION_REPRESENTATION({pds},{rep})")
    st.add("MECHANICAL_DESIGN_GEOMETRIC_PRESENTATION_REPRESENTATION('',(%s),%s)"%(",".join(styled),ctx))
    now=datetime.datetime.now().strftime("%Y-%m-%dT%H:%M:%S")
    with open(path,"w") as f:
        f.write("ISO-10303-21;\nHEADER;\nFILE_DESCRIPTION(('%s envelope model'),'2;1');\n"%name)
        f.write(f"FILE_NAME('{os.path.basename(path)}','{now}',('miniPAR'),(''),'make_3d_models.py','','');\n")
        f.write("FILE_SCHEMA(('AUTOMOTIVE_DESIGN { 1 0 10303 214 1 1 1 1 }'));\nENDSEC;\nDATA;\n")
        for i,e in enumerate(st.e,1): f.write(f"#{i}={e};\n")
        f.write("ENDSEC;\nEND-ISO-10303-21;\n")

def fp(x0,y0,x1,y1,z0,z1,rgb):
    "box given in footprint coords (Y down) -> model coords (Y up)"
    return ((min(x0,x1),-max(y0,y1),z0),(max(x0,x1),-min(y0,y1),z1),rgb)

METAL=(0.78,0.78,0.80); DARK=(0.10,0.10,0.10); GOLD=(0.85,0.68,0.30); BLACK=(0.05,0.05,0.05); TONGUE=(0.25,0.25,0.28)

def usb_c():
    # HRO TYPE-C-31-M-12: shell 8.94 x 7.3 (footprint F.Fab), opening faces +Y (footprint).
    # Height 3.26 mm: envelope value, check against the HRO drawing before using it for an enclosure.
    H=3.26; b=[fp(-4.47,-3.65,4.47,3.65,0.0,H,METAL)]
    b.append(fp(-4.12,3.65,4.12,3.70,0.35,H-0.35,DARK))              # receptacle mouth (dark face)
    b.append(fp(-3.35,3.60,3.35,3.71,1.33,1.93,TONGUE))               # tongue
    for x,w in [(-3.25,.6),(-2.45,.6),(-1.75,.3),(-1.25,.3),(-0.75,.3),(-0.25,.3),(0.25,.3),(0.75,.3),(1.25,.3),(1.75,.3),(2.45,.6),(3.25,.6)]:
        b.append(fp(x-w/2+0.05,-4.5,x+w/2-0.05,-3.65,0.0,0.12,GOLD))  # SMD tails
    for x in (-4.32,4.32):
        b.append(fp(x-0.25,-3.9,x+0.25,-2.36,-1.0,0.0,METAL))         # shell legs into slots
        b.append(fp(x-0.25,0.55,x+0.25,1.55,-1.0,0.0,METAL))
    return b

def as7341():
    # AS7341-DLGM/DLGT OLGA-8: body 2.0 x 3.1 mm (footprint F.Fab); height 1.0 mm (name gives 1.10 max).
    b=[fp(-1.0,-1.55,1.0,1.55,0.0,1.0,BLACK)]
    for y in (-1.2,-0.4,0.4,1.2):
        for x in (-0.64,0.64):
            b.append(fp(x-0.25,y-0.2,x+0.25,y+0.2,0.0,0.03,GOLD))       # LGA pads
    return b

PARTS={"USB_C_Receptacle_HRO_TYPE-C-31-M-12.step":usb_c, "AS7341-DLGT.step":as7341}

if __name__=="__main__":
    out=sys.argv[1] if len(sys.argv)>1 else "."
    for fn,f in PARTS.items():
        write_step(os.path.join(out,fn),fn[:-5],f()); print(os.path.join(out,fn))
