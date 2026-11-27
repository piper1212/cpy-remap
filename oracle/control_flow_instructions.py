"""
# Need to show where execution landed after the hole
index 0-3: LOAD_CONST pad (so pops don't hit an empty stack)
index 4: LOAD_CONST True/False (condition the jump looks at)
index 5: HOLE, arg = 9
index 6-8: traps
index 9: PRINT_EXPR (absolute jump to 9 lands here)
index 10 onwards: traps (relative jump lands at 6 + 9 = 15)

run once w/ True, once w/ False to see which condition makes it jump

"JUMP_FORWARD", "JUMP_ABSOLUTE", "POP_JUMP_IF_TRUE",
"POP_JUMP_IF_FALSE", "JUMP_IF_TRUE_OR_POP", "JUMP_IF_FALSE_OR_POP"
"""

import opcode as stock
from collections import defaultdict

HOLE_AT = 5 # index of hole
TARGET = 9 # absolute landing spot, holds PRINT_EXpR
LENGTH = 24 # total instructions
JUMP_NAMES = ["JUMP_FORWARD", "JUMP_ABSOLUTE", "POP_JUMP_IF_TRUE",
              "POP_JUMP_IF_FALSE", "JUMP_IF_TRUE_OR_POP", "JUMP_IF_FALSE_OR_POP"]

def build_jump_program(hole, cond, LC, PE, T):
    consts = ["p0", "p1", "p2", "p3", cond] # padding then True or False so it's on top of stack
    instrs = [(LC, i) for i in range(len(consts))] # LOAD_CONST the consts
    instrs.append((hole, TARGET)) # opcode being tested w/ arg 9
    while len(instrs) < LENGTH: # (there's 24 instructions total to be found in this file) (eventually)
        instrs.append((PE, 0) if len(instrs) == TARGET else (T, 0)) # PRINT_EXPR at instruction 9 and trap elsewhere
    return instrs, consts 

def get_jump_fingerprint(hole, LC, PE, T, ref_or_target_str, run, signature):
    # ref_or_target_str is "ref" for normal Python or "target" for scrambled Python
    return tuple(signature(run(*build_jump_program(hole, cond, LC, PE, T), on=ref_or_target_str)) for cond in (True, False))
    #run once with True as condition, once with False
    #to build the program, * unpacks (instrs, consts) into run's two arguments, then execute run() with those unpacked values, and pass return values in signature()
    # signature() reduces the run to tuple of (exit code, output, last error, trap line)


# takes in recovered: {value: name} for known opcodes so far and returns {value: name} for the newly found ones
def run_control_flow_stage(recovered, live, T, run, signature, pmap):

    # get recovered scrambled opcodes
    known_names = set(recovered.values())  
    name_to_opcode = {n: v for v, n in recovered.items()}  # flip dict
    LC, PE = name_to_opcode["LOAD_CONST"], name_to_opcode["PRINT_EXPR"]

    # get stock opcodes
    sLC, sPE = stock.opmap["LOAD_CONST"], stock.opmap["PRINT_EXPR"] 
    sT = next(v for v in range(256) if stock.opname[v].startswith("<")) # get normal python trap (first unused number, its opname shows "<0>" bc that shows unused)

    # get reference (normal Python)
    names = [n for n in stock.opmap if n not in known_names] # opcodes that haven't been uncovered yet
    ref = dict(zip(names, pmap(lambda n: get_jump_fingerprint(stock.opmap[n], sLC, sPE, sT, "ref", run, signature), names)))   # name's NORMAL number in the hole, on normal Python
    # ref contains name to fingerprint
    ref_fingerprint_to_opname = defaultdict(list)
    for name, fingerprint in ref.items():
        ref_fingerprint_to_opname[fingerprint].append(name)
    
    # get scrambled
    unknown = [v for v in live if v not in recovered] # scrambled numbers not identified yet
    target_opcode_to_fingerprint = dict(zip(unknown, pmap(                         
        lambda v: get_jump_fingerprint(v, LC, PE, T, "target", run, signature), unknown))) 
    
    # find opcodes
    found_opcode_to_opname = {}
    for opcode, fingerprint in target_opcode_to_fingerprint.items():
        candidates = ref_fingerprint_to_opname.get(fingerprint, []) 
        if len(candidates) == 1 and candidates[0] in JUMP_NAMES:
            found_opcode_to_opname[opcode] = candidates[0]
    
    # extra check
    # keep only names claimed once
    claimed = defaultdict(int)                            # name -> how many numbers claimed it (new keys start at 0)
    for n in found_opcode_to_opname.values():                              # count every claim
        claimed[n] += 1
    return {v: n for v, n in found_opcode_to_opname.items() if claimed[n] == 1} 