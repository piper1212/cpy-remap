"""
# Need to show where execution landed after the hole
index 0-3: LOAD_CONST pad (so pops don't hit an empty stack)
index 4: LOAD_CONST True/False (condition the jump looks at)
index 5: HOLE, arg = 9
index 6-8: traps
index 9: PRINT_EXPR (absolute jump to 9 lands here)
index 10 onwards: traps (relative jump lands at 6 + 9 = 15)

run once w/ True, once w/ False to see which condition makes it jump

JUMP_FORWARD, JUMP_ABSOLUTE, POP_JUMP_IF_TRUE, POP_JUMP_IF_FALSE, JUMP_IF_TRUE_OR_POP, JUMP_IF_FALSE_OR_POP

unconditional jumps
JUMP_FORWARD(delta) - increments bytecode counter by delta, skips forward over block of instructions. (used at end of if block to skip else block)
JUMP_ABSOLUTE(target) - sets bytecode counter directly to target. (often used at end of while loop to jump back to condition check)

conditional jumps (always pop)
POP_JUMP_IF_TRUE(target) - pops top item on stack. if it's truthy, jump to target, else continue to next instruction
POP_JUMP_IF_FALSE(target) - pops top item on stack. if falsy, jump to target

conditional jumps (keep on stack maybe) (these are designed fo rPython's boolean "and" and "or" operators, which return one of the actual operands rather than just True or False. they decide whether to leave top item on stack or pop it based on whether shor-circuiting happens )
JUMP_IF_TRUE_OR_POP(target) - used for or. if top item on stack truthy, leaves on stack and jump to target (short circuits the or)
                                if top item on stack falsy, pop TOS and continue to evaluate right hand side of or
JUMP_IF_FALSE_OR_PoP(target) - used for and. same as above but opposite (if TOS falsy, jump to target which short circuits)

in the jump part of this code, each jump gets the same program, run twice, once w/ True on top of stack and once with False. 
diagram:
index: 0  1  2  3              4            5         6  7  8        9           10 ... 15 ... 23
       pad pad pad pad     True/False   HOLE(arg 9)    trapx3     PRINT_EXPR       traps
stack before the hole (top on the right): p0 p1 p2 p3 True/False

if it fell through to  6, trap, so not a jump
if it landed on 9, PRINT_EXPR prints top of stack, then the trap at 10 reports line 11. if jump kept the True/False, prints True/False. if jump popped it, prints the pad underneath which is "p3"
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
    claimed = defaultdict(int)    # name -> how many numbers claimed it (new keys start at 0)
    for n in found_opcode_to_opname.values():    # count every claim
        claimed[n] += 1
    return {v: n for v, n in found_opcode_to_opname.items() if claimed[n] == 1} 



"""
match instructions: MATCH_MAPPING and MATCH_SEQUENCE

used to implement structural pattern matching (match/case)
for example:
match x:
    case {"a": 1}: ...  this one needs MATCH_MAPPING bc it is a dict
    case [a, b]: ...  this one needs MATCH_SEQUENCE bc it is a sequency (list or tuple) (not a string)
both look at the top of the stack w/out removing it and push True or False on top
MATCH_MAPPING - True if the value is a mapping
MATCH_SEQUENCE - True if the value is a sequence

so need to give them a dict once and a list once
if {}, MATCH_MAPPING prints True, then {}. MATCH_SEQUENCE would print False then {}
if [1], MATCH_SEQUENCE prints True, then [1]. MATCH_MAPPING would print False then [1]. 
"""

MATCH_NAMES = ["MATCH_MAPPING", "MATCH_SEQUENCE"]

#refactor later b/c lots of duplicate code w/ jump stuff

def build_match_program(hole, subject, LC, PE, T):
    consts = ["p0", "p1", "p2", "p3", subject]          # pad, then the dict or list on top
    instrs = [(LC, i) for i in range(len(consts))]      # 0-4: load them
    instrs.append((hole, 0))                            # 5: opcode being tested
    instrs += [(PE, 0)] * 2 + [(T, 0)] * 2              # 6-7: print top two, 8-9: traps
    return instrs, consts


def get_match_fingerprint(hole, LC, PE, T, ref_or_target_str, run, signature):
    return tuple(signature(run(*build_match_program(hole, subject, LC, PE, T), on=ref_or_target_str))
                 for subject in ({}, [1]))              # once with a dict, once with a list


def run_match_stage(recovered, live, T, run, signature, pmap):
    known_names = set(recovered.values())
    name_to_opcode = {n: v for v, n in recovered.items()}
    LC, PE = name_to_opcode["LOAD_CONST"], name_to_opcode["PRINT_EXPR"]
    sLC, sPE = stock.opmap["LOAD_CONST"], stock.opmap["PRINT_EXPR"]
    sT = next(v for v in range(256) if stock.opname[v].startswith("<"))

    # reference: every unknown name on normal Python
    names = [n for n in stock.opmap if n not in known_names]
    ref = dict(zip(names, pmap(lambda n: get_match_fingerprint(stock.opmap[n], sLC, sPE, sT, "ref", run, signature), names)))
    ref_fingerprint_to_opname = defaultdict(list)
    for name, fingerprint in ref.items():
        ref_fingerprint_to_opname[fingerprint].append(name)

    # target: every unknown number on scrambled Python
    unknown = [v for v in live if v not in recovered]
    target_opcode_to_fingerprint = dict(zip(unknown, pmap(
        lambda v: get_match_fingerprint(v, LC, PE, T, "target", run, signature), unknown)))

    # match: exactly one candidate, and it's a MATCH opcode
    found = {}
    for opcode, fingerprint in target_opcode_to_fingerprint.items():
        candidates = ref_fingerprint_to_opname.get(fingerprint, [])
        if len(candidates) == 1 and candidates[0] in MATCH_NAMES:
            found[opcode] = candidates[0]

    # keep only names claimed once
    claimed = defaultdict(int)
    for n in found.values():
        claimed[n] += 1
    return {v: n for v, n in found.items() if claimed[n] == 1}



"""
DICT_UPDATE and DICT_MERGE are stack operations used to combine mappings into a dictionary
DICT_UPDATE(i) - builds dictionary literals that use unpacking. pops the top mapping off the evaluation stack and updates the target dictionary located at stack position i. Duplicates keys, silently overwriting existing keys w/ teh newer values
DICT_MERGE(i) - builds the keyword-argument dictionary when calling a function with multiple unpacked mappings. stack stuff same as DICT_UPDATES. does not do duplicate keys = raises TypeError if a key already exists in target dictionary
DICT_UPDATE used for dict literals. {**a, **b}. duplicate keys allowed, later value wins 
and DICT_MERGE used for function calls. f(**a, **b). duplicate keys error
"""

DICT_NAMES = ["DICT_MERGE", "DICT_UPDATE"]


def build_dict_program(hole, second, LC, PE, T):
    consts = ["p0", "p1", "p2", "p3", {"a": 1}, second]   # pad, target dict, dict to merge in
    instrs = [(LC, i) for i in range(len(consts))]        # 0-5: load them
    instrs.append((hole, 1))                              # 6: opcode being tested, arg 1
    instrs += [(PE, 0)] * 2 + [(T, 0)] * 2                # 7-8: print top two, 9-10: traps
    return instrs, consts


def get_dict_fingerprint(hole, LC, PE, T, ref_or_target_str, run, signature):
    return tuple(signature(run(*build_dict_program(hole, second, LC, PE, T), on=ref_or_target_str))
                 for second in ({"a": 2}, {"b": 2}))      # once with a duplicate key, once without


def run_dict_stage(recovered, live, T, run, signature, pmap):
    known_names = set(recovered.values())
    name_to_opcode = {n: v for v, n in recovered.items()}
    LC, PE = name_to_opcode["LOAD_CONST"], name_to_opcode["PRINT_EXPR"]
    sLC, sPE = stock.opmap["LOAD_CONST"], stock.opmap["PRINT_EXPR"]
    sT = next(v for v in range(256) if stock.opname[v].startswith("<"))

    # reference: every unknown name on normal Python
    names = [n for n in stock.opmap if n not in known_names]
    ref = dict(zip(names, pmap(lambda n: get_dict_fingerprint(stock.opmap[n], sLC, sPE, sT, "ref", run, signature), names)))
    ref_fingerprint_to_opname = defaultdict(list)
    for name, fingerprint in ref.items():
        ref_fingerprint_to_opname[fingerprint].append(name)

    # target: every unknown number on scrambled Python
    unknown = [v for v in live if v not in recovered]
    target_opcode_to_fingerprint = dict(zip(unknown, pmap(
        lambda v: get_dict_fingerprint(v, LC, PE, T, "target", run, signature), unknown)))

    # match: exactly one candidate, and it's a DICT opcode
    found = {}
    for opcode, fingerprint in target_opcode_to_fingerprint.items():
        candidates = ref_fingerprint_to_opname.get(fingerprint, [])
        if len(candidates) == 1 and candidates[0] in DICT_NAMES:
            found[opcode] = candidates[0]

    # keep only names claimed once
    claimed = defaultdict(int)
    for n in found.values():
        claimed[n] += 1
    return {v: n for v, n in found.items() if claimed[n] == 1}