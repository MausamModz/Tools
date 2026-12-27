# Runtime fixes

Extract this project into a fresh directory. Use the included project/jni template.
If you set source_dir, choose a new directory so old generated files cannot be linked.
The supplied dcc.cfg enables allow_init. The original filter.txt is included. Set ndk_dir for your installation.

Run from the dex2c directory with python dcc.py -i fl.apk -o fl-rebuilt.apk.
The APK is unsigned. Align and sign it with your normal Android build tools before installation.
For source export only, use python dcc.py -i fl.apk --no-build.

## Changes

- dcc.py and loader/Protect.smali use the configured loader and library names, preserve existing Application initialization and separate injected instructions with line breaks. Check native registration, smali coverage, library presence and conflicting names. Source export includes registration and stops before APK rewriting.
- Constructor conversion now uses a DEX wrapper and a native helper. A method with inconsistent register types stays in DEX and is logged. Missing ABI libraries stop packaging even with --force-keep-libs.
- dex2c/compiler.py and instruction.py check merged register storage and distinguish field types and method return types in JNI lookup keys.
- dex2c/writer.py preserves destinations on JNI failures, guards reference moves, uses typed array writes and checks exceptions. Handles minimum signed integer divided by minus one and masks shift counts with unsigned left operands.
- project/jni fixes ABI syntax, signed arithmetic wrapping, primitive class initialization failures, saturation at integer limits and global reference leaks.


## Constructors and names

Set allow_init, string_obfuscation and class_obfuscation in dcc.cfg. This build enables all three.
Boolean true and false are preferred. Quoted forms are accepted.
The previous obfuscate key is used if string_obfuscation is absent.

The DEX constructor keeps its original name, parameters, initializer call, and any
eligible early field writes. Look for the private native method it calls. Branches
and loops are allowed when all targets stay inside the delegated body. Unsupported
prefixes, protected regions and branches into the initialization prefix remain in DEX.

In the included APK, com.example.Application.App$Card calls m5e4990f4730074f3 with
the original Activity, Map, boolean and String arguments. This name is reproducible.

string_obfuscation uses the existing compile-time string obfuscator for converted
string literals and JNI method and field lookups. It aliases generated constructor
helpers and the method portion of dynamically registered C++ symbols.
class_obfuscation covers native class lookup strings and descriptors, generated
loader class names and the class portion of dynamically registered C++ symbols.
Static JNI registration requires the original exported names. Existing Android class
and method declarations stay intact for reflection and external callers.
Source code, mapping files and DEX metadata may contain original names. This is
not encryption. Use a clean source_dir when changing settings.

## APK alignment

Normal APK builds run alignment automatically after assembly. Signing is separate.
Keep zipalign_path empty for automatic Android SDK and PATH discovery with a
Python fallback. An explicit executable path forces use of that tool and stops on
failure. The SDK command uses -P 16 and 4, followed by -c -P 16 4.
Native libraries are stored uncompressed for mapping, so APKs may grow.
The converter verifies entry offsets and CRCs before replacing the destination.
For optional external verification use zipalign -c -P 16 -v 4 fl-rebuilt.apk.
Sign the aligned APK with apksigner before installing it. Do not realign after signing.

## Verification scope

The supplied filter selected 19 constructors. 18 emitted native helpers. The other
one (hj0) has only an immediate return after its superclass call. Overall 255 native
implementations were generated with zero conversion exceptions. APKEditor assembled
the rewritten smali and the intermediate APK passed Python alignment and CRC checks.
The new native library, loader installation and execution on Android could not be
verified here. The intermediate APK is not included. Build from this project and sign
the output before installing.
