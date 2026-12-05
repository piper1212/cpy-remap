"""
reoccuring code 
"""
import opcode as stock
from collections import defaultdict


# takes in recovered: {value: name} for known opcodes so far and returns {value: name} for the newly found ones
def run_stage(recovered, live, T, run, signature, pmap, fingerprint_function, NAMES):
    # fingerprint_function is gadget to use. each fingerprint_function is used same way sig_vector used in stage3()
    # NAMES contains the only names this stage is allowed to claim.

    # get recovered scrambled opcodes
    known_names = set(recovered.values())  
    name_to_opcode = {n: v for v, n in recovered.items()}  # flip dict
    LC, PE = name_to_opcode["LOAD_CONST"], name_to_opcode["PRINT_EXPR"]

    # get stock opcodes
    sLC, sPE = stock.opmap["LOAD_CONST"], stock.opmap["PRINT_EXPR"] 
    sT = next(v for v in range(256) if stock.opname[v].startswith("<")) # get normal python trap (first unused number, its opname shows "<0>" bc that shows unused)

    # get reference (normal Python)
    names = [n for n in stock.opmap if n not in known_names] # opcodes that haven't been uncovered yet
    ref = dict(zip(names, pmap(lambda n: fingerprint_function(stock.opmap[n], sLC, sPE, sT, "ref", run, signature, stock.opmap), names)))   # name's NORMAL number in the hole, on normal Python
    # ref contains name to fingerprint
    ref_fingerprint_to_opname = defaultdict(list)
    for name, fingerprint in ref.items():
        ref_fingerprint_to_opname[fingerprint].append(name)
    
    # get scrambled
    unknown = [v for v in live if v not in recovered] # scrambled numbers not identified yet
    target_opcode_to_fingerprint = dict(zip(unknown, pmap(                         
        lambda v: fingerprint_function(v, LC, PE, T, "target", run, signature, name_to_opcode), unknown))) 
    
    # find opcodes by checking the signatures for each opcode gotten by running fingerprint_function() on ref python and on scrambled python
    found_opcode_to_opname = {}
    for opcode, fingerprint in target_opcode_to_fingerprint.items():
        candidates = ref_fingerprint_to_opname.get(fingerprint, [])  
        if len(candidates) == 1 and candidates[0] in NAMES:
            found_opcode_to_opname[opcode] = candidates[0]
    
    # extra check
    # keep only names claimed once
    claimed = defaultdict(int)    # name -> how many numbers claimed it (new keys start at 0)
    for n in found_opcode_to_opname.values():    # count every claim
        claimed[n] += 1
    return {v: n for v, n in found_opcode_to_opname.items() if claimed[n] == 1} 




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


HOLE_AT = 5 # index of hole
TARGET = 9 # absolute landing spot, holds PRINT_EXpR
LENGTH = 24 # chosen padding amount
JUMP_NAMES = ["JUMP_FORWARD", "JUMP_ABSOLUTE", "POP_JUMP_IF_TRUE",
              "POP_JUMP_IF_FALSE", "JUMP_IF_TRUE_OR_POP", "JUMP_IF_FALSE_OR_POP"]

def build_jump_program(hole, cond, LC, PE, T):
    consts = ["p0", "p1", "p2", "p3", cond] # padding then True or False so it's on top of stack
    # example ["p0", "p1", "p2", "p3", True]
    instrs = [(LC, i) for i in range(len(consts))] # LOAD_CONST the consts
    # example [(100,0), (100,1), (100,2), (100,3), (100,4)]
    instrs.append((hole, TARGET)) # opcode being tested w/ arg 9
    # example instrs.append((113, 9))
    # gives [(100,0), (100,1), (100,2), (100,3), (100,4), (113, 9)]
    while len(instrs) < LENGTH: # pad to 24
        instrs.append((PE, 0) if len(instrs) == TARGET else (T, 0)) # PRINT_EXPR at instruction 9 and trap elsewhere
    return instrs, consts 
    # example [(100,0), (100,1), (100,2), (100,3), (100,4), (113, 9) + padding and trap], ["p0", "p1", "p2", "p3", True]

#name_to_opcode is now passed in. wll pass in stock.opmap for ref. for target, pass in current name_to_opcode which is current dict of discovered opcodes so far
def get_jump_fingerprint(hole, LC, PE, T, ref_or_target_str, run, signature, name_to_opcode):
    # ref_or_target_str is "ref" for normal Python or "target" for scrambled Python
    return tuple(signature(run(*build_jump_program(hole, cond, LC, PE, T), on=ref_or_target_str)) for cond in (True, False))
    #run once with True as condition, once with False
    #to build the program, * unpacks (instrs, consts) into run's two arguments, then execute run() with those unpacked values, and pass return values in signature()
    # signature() reduces the run to tuple of (exit code, output, last error, trap line)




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


def get_match_fingerprint(hole, LC, PE, T, ref_or_target_str, run, signature, name_to_opcode):
    return tuple(signature(run(*build_match_program(hole, subject, LC, PE, T), on=ref_or_target_str))
                 for subject in ({}, [1]))              # once with a dict, once with a list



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


def get_dict_fingerprint(hole, LC, PE, T, ref_or_target_str, run, signature, name_to_opcode):
    return tuple(signature(run(*build_dict_program(hole, second, LC, PE, T), on=ref_or_target_str))
                 for second in ({"a": 2}, {"b": 2}))      # once with a duplicate key, once without

"""
EXTENDED_ARG
prefix opcode used to pass args larger than 1 byte (greater than 255) to the instruction immediately after
When Python VM sees EXTENDED_ARG, it takes its 1-byte arg, shifts it left by 8 bits, adn combines it w/ the arg of the next instruction
Python can chain on multiple EXTENDED_ARG before an instruction depending on how many bytes are needed
example:
EXTENDED_ARG 1 -> 1 shifted left by 8 is 256
LOAD_CONST 44 -> low byte 44. so (256 + 44 = 300)
so LOAD_CONST 300
"""

EXTENDED_ARG_NAMES = ["EXTENDED_ARG"]


def build_extended_arg_program(hole, LC, PE, T):
    consts = ["p0", "p1", "p2", "p3"] + ["a"] * 297    # pad and filler so it goes to 301
    consts[44] = "load_const_value"
    consts[300] = "load_const_plus_extended_arg_value"
    instrs = [(LC, i) for i in range(4)] #padding
    instrs.append((hole, 1)) # to find EXTENDED_ARG. arg 1
    instrs += [(LC, 44), (PE, 0), (PE, 0), (T, 0), (T, 0)]
    return instrs, consts

def get_extended_arg_fingerprint(hole, LC, PE, T, ref_or_target_str, run, signature, name_to_opcode):
    return (signature(run(*build_extended_arg_program(hole, LC, PE, T), on=ref_or_target_str, varnames=("x", "y"))),)
    #return tuple(signature(run(*build_dict_program(hole, second, LC, PE, T), on=ref_or_target_str))
    #             for second in ({"a": 2}, {"b": 2}))      # once with a duplicate key, once without


"""
ROT_N takes the top item off the stack and moves it to position n, and the iteams above that posititon shift up by one

"""

ROT_N_NAMES = ["ROT_N"]

def build_rot_n_program(hole, LC, PE, T):
    consts = ["p0", "p1", "p2", "p3"] + ["a", "b", "c", "d", "e"] 
    instrs = [(LC, i) for i in range(len(consts))] 
    instrs.append((hole, 5)) # ROT_N 5
    instrs += [(PE, 0),(PE, 0),(PE, 0),(PE, 0),(PE, 0), (T, 0), (T, 0)] # we loaded p0 - e. PE prints most recent so would print edcba if hadn't done rot_n but rot_n moves shit
    # so if we have on stack (last to most recent) p0, p1, p2, p3, a, b, c, d, e. rot_n 5 does p0, p1, p2, p3, e, a, b, c, d (d moves down 5 spots including the first position so itself. then rest move up)
    return instrs, consts

def get_rot_n_fingerprint(hole, LC, PE, T, ref_or_target_str, run, signature, name_to_opcode):
    return (signature(run(*build_rot_n_program(hole, LC, PE, T), on=ref_or_target_str, varnames=("x", "y", "x3", "x4", "x5", "x6"))),)
    # fixed rot_n by adding 5 varnames (was colliding w/ STORE_FAST before)
    # varnames is list of local varaible names for test program
    # make_code uses it to decide how many local varaible slots the program gets
    # there are some opcodes that use their argument as a local slot number like the _FAST ones. so need to have enough varnames for arguement to ensure correctness

"""
NOP, SETUP_ANNOTATIONS
they look the same bc setup annotations only creates variable called __annotations__ it doesn't touch stack or print anything so appears like a NOP
DELETE_NAME will let us see if SETUP_ANNOTATIONS ran bc DELETE_NAME 0 will delete variable whose name is names[0] so if i do names = ("__annotations__") it'll delete w/ no error and just go to trap. if it doesn't exist, will get NameError bc __annotations__ not defined.
DELETE_NAME was already recovered in the mass unscrambling
"""
NOP_AND_ANNOTATIONS_NAMES = ["NOP", "SETUP_ANNOTATIONS"]

def build_nop_and_annotations_program(hole, LC, PE, T, DN):
    consts = ["p0", "p1", "p2", "p3"] + ["a", "b", "c", "d"] 
    instrs = [(LC, i) for i in range(len(consts))] # push p0 p1 p2 p3 a b c d
    instrs += [(DN, 0), (hole, 2)] # del annotations and opcode being tested. need to delete annotations in case it existed before, then setup annotations would add back so we can test
    instrs += [(PE, 0),(PE, 0),(PE, 0),(PE, 0), (DN, 0), (T, 0), (T, 0)] # print d c b a to check stack is untouched. do del annotations again bc it will work only if the hole instruction recreated it meaning hole instruction is SETUP_ANNOTATIONS
    return instrs, consts

def get_nop_and_annotations_fingerprint(hole, LC, PE, T, ref_or_target_str, run, signature, name_to_opcode):
    DN = name_to_opcode["DELETE_NAME"]
    return (signature(run(*build_nop_and_annotations_program(hole, LC, PE, T, DN), on=ref_or_target_str, varnames=("x", "y", "x3"), names=("__annotations__",))),)
    # fixed rot_n by adding 5 varnames (was colliding w/ STORE_FAST before)
    # varnames is list of local varaible names for test program
    # make_code uses it to decide how many local varaible slots the program gets
    # there are some opcodes that use their argument as a local slot number like the _FAST ones. so need to have enough varnames for arguement to ensure correctness

"""
IMPORT_FROM
IMPORT_FROM(namei) loads an attribute named co_names[namei] from the module currently on top of evaluation stack and pushes that attribute onto the stack w/out popping the module
generated when executing (from module import item) statements
before execution, imported module object is at TOS
after, newly retrieved object at TOS and module after it

IMPORT_NAME and IMPORT_FROM used together
need to import attribute that isn't a built-in name so it doesn't tie w/ LOAD_NAME and LOAD_GLOBAL
going to import sys.maxsize
IMPORT_NAME (found in the mass unscrambling stage3) pops level and fromlist and pushes the module
IMPORT_FROM n reads attribute names[n] from the module on top and pushes it. module stays on stack tho
for what level and fromlist are:
    __import__(name, globals=None, locals=None, fromlist=(), level=0)
they are the two args IMPORT_NAME needs. level says whether it's an absolute or relative import. 0 means absolute, like import sys, so that is what we pushed below
fromlist is the list of names in a from _ import _ statment. import sys uses None so None is pushed below
names = ("sys", "maxsize")
IMPORT_FROM 1 pushes sys.maxsize
"""
IMPORT_FROM_NAMES = ["IMPORT_FROM"]

def build_import_from_program(hole, LC, PE, T, IN):
    consts = ["p0", "p1", "p2", "p3", 0, None] #level=0, fromlist=None. (args needed for IMPORT_NAME on stack)
    instrs = [(LC, i) for i in range(len(consts))] 
    instrs += [(IN, 0), (hole, 1)] 
    instrs += [(PE, 0),(PE, 0), (T, 0), (T, 0)] # will print top 2 on stack - this is the 9223372036854775807 (from printing sys.maxsize which IMPORT_FROM had pushed). then the second thing printed is module 'sys' from IMPORT_NAME
    return instrs, consts

def get_import_from_fingerprint(hole, LC, PE, T, ref_or_target_str, run, signature, name_to_opcode):
    IN = name_to_opcode["IMPORT_NAME"]
    return (signature(run(*build_import_from_program(hole, LC, PE, T, IN), on=ref_or_target_str, varnames=("x", "y", "x3"), names=("sys", "maxsize"))),)
    

"""
FOR_ITER
FOR_ITER drives for loops by pulling the next item from an iterator at the top of the evaluation stack, pushing that item onto the stack if available, or popping the iterator and jumping forward when not
top of stack is an iterator
FOR_ITER asks for next item
if next item exists:
    pushes the item on top, leaves iterator below it and moves onto next instruction
else (iterator empty):
    pops iterator and jumps forward by its argument (relative jump out of loop)
so need to check w/ both item exists and also w/ iterator empty

"""

FOR_ITER_NAMES = ["FOR_ITER"]

def build_for_iter_program(hole, items, LC, PE, T, IN, IF, CF):
    consts = ["p0", "p1", "p2", "p3", 0, None, items] #level=0, fromlist=None. (args needed for IMPORT_NAME on stack). then items, the tuple to iterate
    instrs = [(LC, i) for i in range(4)] #padding
    instrs += [(LC, 4), (LC, 5), (IN, 0)] # push level=0. psuh fromlist=None. then do IMPORT_NAME names[0] which is builtins. so push module builtins. this is done bc GET_ITER not found yet. so need builtin function iter() to make an iterator for the stack
    instrs.append((IF, 1)) # IMPORT_FROM 1 (loads attribute from the module sitting on top of stack and pushes that atribute onto stack. so this pushes builtins.iter which we need)
    instrs += [(LC, 6), (CF, 1)] # push items. then do CALL_FUNCTION iter. so does iter(items). iterator on top of stack
    instrs += [(hole, 5)] # opcode being tested, arg 5
    instrs += [(PE, 0),(PE, 0)]
    instrs += [(T, 0),(T, 0),(T, 0),(T, 0),(T, 0),(T, 0),(T, 0),(T, 0),(T, 0),(T, 0),(T, 0),(T, 0),(T, 0),(T, 0),(T, 0),(T, 0),(T, 0),(T, 0),(T, 0),(T, 0),(T, 0),(T, 0)]
    return instrs, consts

def get_for_iter_fingerprint(hole, LC, PE, T, ref_or_target_str, run, signature, name_to_opcode):
    IN = name_to_opcode["IMPORT_NAME"]
    IF = name_to_opcode["IMPORT_FROM"]
    CF = name_to_opcode["CALL_FUNCTION"]
    return tuple((signature(run(*build_for_iter_program(hole, items, LC, PE, T, IN, IF, CF), on=ref_or_target_str, varnames=("x", "y", "x3", "x4", "x5", "x6"), names=("builtins", "iter"))) for items in ((7, 8), ())))
    

"""
GET_ITER
used at start of every loop
GET_ITER - TypeError: 'coroutine' object is not iterable
GET_YIELD_FROM_ITER - TypeError: cannot 'yield from' a coroutine object in a non-coroutine generator
"""

GET_ITER_NAMES = ["GET_ITER",  "GET_YIELD_FROM_ITER"]

def build_get_iter_program(hole, LC, PE, T, IN, IF, CF):
    consts = ["p0", "p1", "p2", "p3", 0, None, 0] 
    instrs = [(LC, i) for i in range(4)] #padding
    instrs += [(LC, 4), (LC, 5), (IN, 0)] # import asyncio
    instrs.append((IF, 1)) # push asyncio.sleep
    instrs += [(LC, 6), (CF, 1)] # sleep(0)
    instrs += [(hole, 0)] # opcode being tested,
    instrs += [(PE, 0)]
    instrs += [(T, 0),(T, 0)]
    return instrs, consts

def get_get_iter_fingerprint(hole, LC, PE, T, ref_or_target_str, run, signature, name_to_opcode):
    IN = name_to_opcode["IMPORT_NAME"]
    IF = name_to_opcode["IMPORT_FROM"]
    CF = name_to_opcode["CALL_FUNCTION"]
    return tuple((signature(run(*build_get_iter_program(hole, LC, PE, T, IN, IF, CF), on=ref_or_target_str, varnames=("x", "y", "x3", "x4", "x5", "x6"), names=("asyncio", "sleep"))),))
    

# finger hurt here

"""
SETUP_FINALLY(delta) - start of a try: block. if an error happens later, jump forward delta to the handler.
  on error: stack is cut back to its height at SETUP_FINALLY, 6 values pushed
  (prev exc tb/value/type, then this exc tb/value/type, type on top), jump to handler
the trap itself raises SystemError, so HOLE (arg 3) then trap -> error is caught -> handler at 6+3 = 9

SETUP_ASYNC_WITH does the same but records the stack height 1 lower, so the cut also removes 'top'.
it's still unknown when this stage runs, so we have to tell them apart:
handler prints exc type, value, traceback (3 prints)
then ROT_FOUR x3 brings the item under the remaining 3 exception values to the top, DUP_TOP + PRINT shows it,
ROT_FOUR once more restores the order (4 rotations = back to start) so the exception cleanup doesn't crash
  SETUP_FINALLY    -> that item is 'top'
  SETUP_ASYNC_WITH -> 'top' was cut off -> that item is 'p3'
only claim SETUP_FINALLY: diego's stage finds SETUP_ASYNC_WITH through the compiler
"""

SETUP_FINALLY_NAMES = ["SETUP_FINALLY"]


def build_setup_finally_program(hole, LC, PE, T, R4, DT):
    # R4 = ROT_FOUR, DT = DUP_TOP numbers for this interpreter
    consts = ["p0", "p1", "p2", "p3", "top"]
    instrs = [(LC, i) for i in range(5)]           # 0-4: push p0 p1 p2 p3 top
    instrs.append((hole, 3))                       # 5: opcode being tested, handler at 6 + 3 = 9
    instrs += [(T, 0)] * 3                         # 6-8: trap at 6 raises the error
    instrs += [(PE, 0)] * 3                        # 9-11: handler prints exc type, value, traceback
    instrs += [(R4, 0)] * 3                        # 12-14: bring the 4th item to the top
    instrs += [(DT, 0), (PE, 0)]                   # 15-16: print a copy of it
    instrs.append((R4, 0))                         # 17: restore order
    instrs += [(T, 0)] * 4                         # 18-21: traps
    return instrs, consts


def get_setup_finally_fingerprint(hole, LC, PE, T, ref_or_target_str, run, signature, name_to_opcode):
    R4 = name_to_opcode["ROT_FOUR"]
    DT = name_to_opcode["DUP_TOP"]
    return (signature(run(*build_setup_finally_program(hole, LC, PE, T, R4, DT), on=ref_or_target_str,
                          varnames=("x", "y", "z", "w"))),)




"""
the last 4. all run AFTER diego_stage (POP_TOP's only twin, GEN_START, is found there)
the exception ones use SETUP_FINALLY to set up a try block; the trap's SystemError is the error that gets caught
"""

# ---------------- POP_BLOCK: ends a try: block normally (removes the handler, no jump)
# SETUP_FINALLY 4 (handler at 6+4=10) -> HOLE -> trap at 7
#   POP_BLOCK: handler removed -> error NOT caught -> trap line 8, nothing printed
#   anything else: error caught -> handler prints the exception
POP_BLOCK_NAMES = ["POP_BLOCK"]

def build_pop_block_program(hole, LC, PE, T, SF):
    consts = ["p0", "p1", "p2", "p3", "top"]
    instrs = [(LC, i) for i in range(5)]           # 0-4
    instrs += [(SF, 4), (hole, 0)]                 # 5: try block, handler at 10. 6: opcode being tested
    instrs += [(T, 0)] * 3                         # 7-9: trap at 7 raises
    instrs += [(PE, 0)] * 3                        # 10-12: handler prints exc type, value, traceback
    instrs += [(T, 0)] * 4
    return instrs, consts

def get_pop_block_fingerprint(hole, LC, PE, T, ref_or_target_str, run, signature, name_to_opcode):
    SF = name_to_opcode["SETUP_FINALLY"]
    return (signature(run(*build_pop_block_program(hole, LC, PE, T, SF), on=ref_or_target_str, varnames=("x",))),)


# ---------------- POP_EXCEPT: ends an except: handler (removes handler block, restores prev exception, pops 3)
# SETUP_FINALLY 3 -> trap (caught) -> handler at 9: PRINT x3 (this exc) -> HOLE -> PRINT
#   POP_EXCEPT pops the 3 prev-exception values -> next print shows 'top'
POP_EXCEPT_NAMES = ["POP_EXCEPT"]

def build_pop_except_program(hole, LC, PE, T, SF):
    consts = ["p0", "p1", "p2", "p3", "top"]
    instrs = [(LC, i) for i in range(5)]           # 0-4
    instrs.append((SF, 3))                         # 5: try block, handler at 9
    instrs += [(T, 0)] * 3                         # 6-8: trap at 6 raises -> caught
    instrs += [(PE, 0)] * 3                        # 9-11: print exc type, value, traceback
    instrs += [(hole, 0), (PE, 0)]                 # 12: opcode being tested. 13: print what's on top now
    instrs += [(T, 0)] * 4
    return instrs, consts

def get_pop_except_fingerprint(hole, LC, PE, T, ref_or_target_str, run, signature, name_to_opcode):
    SF = name_to_opcode["SETUP_FINALLY"]
    return (signature(run(*build_pop_except_program(hole, LC, PE, T, SF), on=ref_or_target_str, varnames=("x",))),)


# ---------------- RERAISE: re-raises the exception on top of the stack (raise inside except/finally)
# SETUP_FINALLY 3 -> trap (caught) -> handler at 9: HOLE -> PRINT
#   RERAISE: raises the SystemError again immediately -> nothing printed, ends with the original error
RERAISE_NAMES = ["RERAISE"]

def build_reraise_program(hole, LC, PE, T, SF):
    consts = ["p0", "p1", "p2", "p3", "top"]
    instrs = [(LC, i) for i in range(5)]           # 0-4
    instrs.append((SF, 3))                         # 5: try block, handler at 9
    instrs += [(T, 0)] * 3                         # 6-8: trap at 6 raises -> caught
    instrs += [(hole, 0), (PE, 0)]                 # 9: opcode being tested. 10: print
    instrs += [(T, 0)] * 4
    return instrs, consts

def get_reraise_fingerprint(hole, LC, PE, T, ref_or_target_str, run, signature, name_to_opcode):
    SF = name_to_opcode["SETUP_FINALLY"]
    return (signature(run(*build_reraise_program(hole, LC, PE, T, SF), on=ref_or_target_str, varnames=("x",))),)


# ---------------- POP_TOP: removes the top value
# a b c d -> HOLE -> PRINT x3:  POP_TOP prints c b a (d is gone)
POP_TOP_NAMES = ["POP_TOP"]

def build_pop_top_program(hole, LC, PE, T):
    consts = ["p0", "p1", "p2", "p3", "a", "b", "c", "d"]
    instrs = [(LC, i) for i in range(len(consts))]   # push p0 p1 p2 p3 a b c d
    instrs += [(hole, 0)] + [(PE, 0)] * 3 + [(T, 0)] * 2
    return instrs, consts

def get_pop_top_fingerprint(hole, LC, PE, T, ref_or_target_str, run, signature, name_to_opcode):
    return (signature(run(*build_pop_top_program(hole, LC, PE, T), on=ref_or_target_str, varnames=("x",))),)