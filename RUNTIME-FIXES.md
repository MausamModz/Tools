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


## Constructors

Set allow_init to true to delegate eligible constructor bodies to a private native
dccInit method. The original DEX constructor keeps its parameters, early field
writes and superclass or delegate call. Branches must stay within the delegated
body. Unsupported constructors remain in DEX.

The converter copies APKEditor output directly to the requested output path.
Use a fresh project directory to avoid reusing older generated sources.
