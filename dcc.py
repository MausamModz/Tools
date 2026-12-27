#!/usr/bin/env python3
# -*- coding: utf-8 -*-
import argparse
import re
from sys import setrecursionlimit
from json import load
from io import BytesIO
from zipfile import ZipFile
from os import cpu_count, listdir, makedirs, name, path, sep
from logging import basicConfig, getLogger, INFO
from androguard.core.analysis import analysis
from androguard.core.bytecodes import dvm
from dex2c.compiler import Dex2C
from dex2c import constructors
from dex2c.util import (
    JniLongName,
    get_method_triple,
    get_access_method,
    is_synthetic_method,
    is_native_method,
)
from subprocess import check_call, check_output, run, STDOUT
from random import choice
from string import ascii_letters, digits
from shutil import copy, move, make_archive, rmtree, copytree

APKEDITOR = "tools/APKEditor.jar"
MANIFEST_EDITOR = "tools/manifest-editor.jar"
Logger = getLogger("dcc")
basicConfig(level=INFO)


def flag(value):
    if isinstance(value, bool):
        return value
    if isinstance(value, str) and value.strip().lower() in ("true", "false"):
        return value.strip().lower() == "true"
    raise ValueError(f"Expected a boolean, got {value!r}")


class MethodFilter(object):
    def __init__(self, configure, vm, skip_synthetic_methods, allow_init_methods):
        self._compile_filters = []
        self._keep_filters = []
        self._compile_full_match = set()
        self.conflict_methods = set()
        self.native_methods = set()
        self.annotated_methods = set()
        self.skip_synthetic_methods = skip_synthetic_methods
        self.allow_init_methods = allow_init_methods
        self._load_filter_configure(configure)
        self._init_conflict_methods(vm)
        self._init_native_methods(vm)
        self._init_annotation_methods(vm)

    def _load_filter_configure(self, configure):
        if not path.exists(configure):
            return
        with open(configure) as fp:
            for line in fp:
                line = line.strip()
                if not line or line[0] == "#":
                    continue
                if line[0] == "!":
                    line = line[1:].strip()
                    self._keep_filters.append(re.compile(line))
                elif line[0] == "=":
                    line = line[1:].strip()
                    self._compile_full_match.add(line.replace(";->", ";", 1))
                else:
                    self._compile_filters.append(re.compile(line))

    def _init_conflict_methods(self, vm):
        all_methods = {}
        for m in vm.get_methods():
            method_triple = get_method_triple(m, return_type=False)
            if method_triple in all_methods:
                self.conflict_methods.add(m)
                self.conflict_methods.add(all_methods[method_triple])
            else:
                all_methods[method_triple] = m

    def _init_native_methods(self, vm):
        for m in vm.get_methods():
            cls_name, name, _ = get_method_triple(m)
            access = get_access_method(m.get_access_flags())
            if "native" in access:
                self.native_methods.add((cls_name, name))

    def _add_annotation_method(self, method):
        if not is_synthetic_method(method) and not is_native_method(method):
            self.annotated_methods.add(method)

    def _init_annotation_methods(self, vm):
        for c in vm.get_classes():
            adi_off = c.get_annotations_off()
            if adi_off == 0:
                continue
            adi = vm.CM.get_obj_by_offset(adi_off)
            annotated_class = False
            # ref:https://github.com/androguard/androguard/issues/175
            if adi.get_class_annotations_off() != 0:
                ann_set_item = vm.CM.get_obj_by_offset(adi.get_class_annotations_off())
                for aoffitem in ann_set_item.get_annotation_off_item():
                    annotation_item = vm.CM.get_obj_by_offset(
                        aoffitem.get_annotation_off()
                    )
                    encoded_annotation = annotation_item.get_annotation()
                    type_desc = vm.CM.get_type(encoded_annotation.get_type_idx())
                    if type_desc.endswith("Dex2C;"):
                        annotated_class = True
                        for method in c.get_methods():
                            self._add_annotation_method(method)
                        break
            if not annotated_class:
                for mi in adi.get_method_annotations():
                    method = vm.get_method_by_idx(mi.get_method_idx())
                    ann_set_item = vm.CM.get_obj_by_offset(mi.get_annotations_off())
                    for aoffitem in ann_set_item.get_annotation_off_item():
                        annotation_item = vm.CM.get_obj_by_offset(
                            aoffitem.get_annotation_off()
                        )
                        encoded_annotation = annotation_item.get_annotation()
                        type_desc = vm.CM.get_type(encoded_annotation.get_type_idx())
                        if type_desc.endswith("Dex2C;"):
                            self._add_annotation_method(method)

    def decision(self, method, dynamic_register):
        triple = get_method_triple(method)
        owner, name, proto = triple
        full = "".join(triple)
        smali = owner + "->" + name + proto
        def matches(rule):
            return rule.search(full) or ("->" in rule.pattern and rule.search(smali))
        if not (full in self._compile_full_match or method in self.annotated_methods
                or any(matches(rule) for rule in self._compile_filters)):
            return None
        if any(matches(rule) for rule in self._keep_filters):
            return "excluded by filter"
        if is_native_method(method):
            return "already native"
        if method.get_code() is None:
            return "no bytecode"
        if name == "<clinit>":
            return "class initializer kept for startup"
        if name == "<init>" and not self.allow_init_methods:
            return "allow_init disabled"
        if self.skip_synthetic_methods and is_synthetic_method(method):
            return "synthetic excluded"
        # RegisterNatives binds the complete descriptor, including the result.
        if not dynamic_register:
            if method in self.conflict_methods:
                return "return overload needs dynamic registration"
            if (owner, name) in self.native_methods:
                return "native overload needs dynamic registration"
        return "compile"

    def should_compile(self, method, dynamic_register=False):
        return self.decision(method, dynamic_register) == "compile"


class APKEditor:
    def compile_apk(decompiled_dir):
        unsigned_apk = make_temp_file("-unsigned.apk")
        check_call(
            [
                "java",
                "-jar",
                APKEDITOR,
                "b",
                "-no-cache",
                "-f",
                "-i",
                decompiled_dir,
                "-o",
                unsigned_apk,
            ],
            stderr=STDOUT,
        )
        return unsigned_apk

    def compile_dex(decompiled_dir, api, output_dex):
        check_call(
            [
                "java",
                "-cp",
                APKEDITOR,
                "org.jf.smali.Main",
                "a",
                "-a",
                api,
                "-o",
                output_dex,
                decompiled_dir,
            ],
            stderr=STDOUT,
        )
        return output_dex

    def decompile_apk(apk):
        outdir = make_temp_dir("dcc-APKEditor-")
        check_call(
            [
                "java",
                "-jar",
                APKEDITOR,
                "d",
                "-f",
                "-t",
                "raw",
                "-i",
                apk,
                "-o",
                outdir,
            ],
            stderr=STDOUT,
        )
        return outdir

    def decompile_dex(dex, api):
        outdir = make_temp_dir("dcc-APKEditor-")
        check_call(
            [
                "java",
                "-cp",
                APKEDITOR,
                "org.jf.baksmali.Main",
                "d",
                "-a",
                api,
                "-o",
                outdir,
                dex,
            ],
            stderr=STDOUT,
        )
        return outdir

    def get_info(apk_file, flag):
        man = check_output(
            ["java", "-jar", APKEDITOR, "info", flag, "-i", apk_file],
            stderr=STDOUT,
        ).decode()
        return man.split('"')[1] if man else ""


class DCC:
    def __init__(self, args_, ndk_build_):
        self.input_file = args_["input"]
        self.out_file = args_["output"]
        self.is_apk, self.min_sdk = is_apk(self.input_file)
        self.is_dex, self.api = (False, -1) if self.is_apk else is_dex(self.input_file)
        self.obfuscate = flag(args_.get("obfuscate", False))
        self.dynamic_register = args_["dynamic_register"]
        self.skip_synthetic_methods = args_["skip_synthetic"]
        self.allow_init_methods = args_["allow_init"]
        self.ignore_app_lib_abis = args_["force_keep_libs"]
        self.do_compile = not args_["no_build"]
        self.filter_cfg = args_["filter"]
        self.custom_loader = args_["custom_loader"]
        self.force_custom_loader = args_["force_custom_loader"]
        self.lib_name = args_["lib_name"]
        self.project_dir = args_["source_dir"]
        self.source_archive = args_["project_archive"]
        self.ndk_build = ndk_build_
        self.dex_files = None
        self.compiled_methods = None
        self.method_prototypes = None

    def build_project(self):
        check_call(
            [self.ndk_build, "-j%d" % cpu_cnt(), "-C", self.project_dir], stderr=STDOUT
        )

    def copy_compiled_libs(self):
        compiled_libs_dir = path.join(self.project_dir, "libs")
        decompiled_libs_dir = path.join(self.decompiled_dir, "root", "lib")
        if not path.isdir(compiled_libs_dir) or not listdir(compiled_libs_dir):
            raise RuntimeError("No native libraries were built")
        for abi in listdir(compiled_libs_dir):
            library = path.join(compiled_libs_dir, abi, "lib" + self.lib_name + ".so")
            if not path.isfile(library) or path.getsize(library) == 0:
                raise RuntimeError(f"Missing or empty {library}")
        if self.is_dex:
            copytree(compiled_libs_dir, path.join(self.dex_dir, "lib"))
            return
        if not path.exists(decompiled_libs_dir) or not listdir(decompiled_libs_dir):
            copytree(compiled_libs_dir, decompiled_libs_dir, dirs_exist_ok=True)
            return
        for abi in listdir(decompiled_libs_dir):
            dst = path.join(decompiled_libs_dir, abi)
            src = path.join(compiled_libs_dir, abi)
            if not path.exists(src) and abi == "armeabi":
                src = path.join(compiled_libs_dir, "armeabi-v7a")
                Logger.warning(" Use armeabi-v7a for armeabi")
            if not path.exists(src):
                raise RuntimeError("Missing native library for APK ABI %s" % abi)
            libnc = path.join(src, "lib" + self.lib_name + ".so")
            if path.exists(path.join(dst, path.basename(libnc))):
                raise RuntimeError("Library already exists in APK. Choose a different --lib-name")
            copy(libnc, dst)

    def native_class_methods(self, smali_path):
        def next_line():
            return fp.readline()

        def handle_annotanion():
            while True:
                line = next_line()
                if not line:
                    break
                s = line.strip()
                code_lines.append(line)
                if s == ".end annotation":
                    break
                else:
                    continue

        def handle_method_body():
            while True:
                line = next_line()
                if not line:
                    break
                s = line.strip()
                if s == ".end method":
                    break
                elif s.startswith(".annotation runtime") and s.find("Dex2C") < 0:
                    code_lines.append(line)
                    handle_annotanion()
                else:
                    continue

        code_lines = []
        class_name = ""
        with open(smali_path, "r") as fp:
            while True:
                line = next_line()
                if not line:
                    break
                code_lines.append(line)
                line = line.strip()
                if line.startswith(".class"):
                    class_name = line.split()[-1]
                elif line.startswith(".method"):
                    current_method = line.split()[-1]
                    param = current_method.find("(")
                    name, proto = current_method[:param], current_method[param:]
                    info = self.constructors.get((class_name, name, proto))
                    if info:
                        body = []
                        for item in fp:
                            if item.strip() == ".end method":
                                break
                            body.append(item)
                        else:
                            raise ValueError(f"Unterminated constructor in {smali_path}")
                        code_lines.extend(constructors.wrapper(body, class_name, proto, info))
                        self.rewritten.add((class_name, info.helper, proto))
                    elif (class_name, name, proto) in self.compiled_methods:
                        if line.find(" native ") < 0:
                            # DEX declared-synchronized methods normally use explicit
                            # monitor bytecode, retained in the generated JNI body.
                            code_lines[-1] = code_lines[-1].replace(
                                current_method, "native " + current_method
                            )
                        self.rewritten.add((class_name, name, proto))
                        handle_method_body()
                        code_lines.append(".end method\n")
        with open(smali_path, "w") as fp:
            fp.writelines(code_lines)

    def native_compiled_dexes(self):
        Logger.info(" Editing smali files")
        todo = []
        if self.is_apk:
            classes_output = list(
                filter(
                    lambda x: x.find("classes") >= 0,
                    listdir(path.join(self.decompiled_dir, "smali")),
                )
            )
            for classes in classes_output:
                for method_triple in self.compiled_methods.keys():
                    cls_name, name, proto = method_triple
                    cls_name = cls_name[1:-1]  # strip L;
                    smali_path = (
                        path.join(
                            path.join(self.decompiled_dir, "smali"), classes, cls_name
                        )
                        + ".smali"
                    )
                    if path.exists(smali_path):
                        todo.append(smali_path)
        else:
            for method_triple in self.compiled_methods.keys():
                cls_name, name, proto = method_triple
                cls_name = cls_name[1:-1]  # strip L;
                smali_path = path.join(self.decompiled_dir, cls_name) + ".smali"
                if path.exists(smali_path):
                    todo.append(smali_path)
        self.rewritten = set()
        for smali_path in sorted(set(todo)):
            self.native_class_methods(smali_path)
        missing = self.compiled_methods.keys() - self.rewritten
        if missing:
            raise RuntimeError("Missing smali methods: %r" % sorted(missing)[:5])

    def write_compiled_methods(self):
        source_dir = path.join(self.project_dir, "jni", "nc")
        if not path.exists(source_dir):
            makedirs(source_dir)
        used = set()
        for index, (method_triple, code) in enumerate(self.compiled_methods.items()):
            stem = self.symbols[method_triple]
            # Keep long exported JNI names intact. Only shorten the file path.
            if len(stem) > 180 or stem.casefold() in used:
                stem = "dcc_method_%d" % index
            used.add(stem.casefold())
            filepath = path.join(source_dir, stem) + ".cpp"
            try:
                with open(filepath, "w", encoding="utf-8") as fp:
                    fp.write('#include "Dex2C.h"\n' + code)
            except Exception as e:
                raise RuntimeError(f"Cannot write {filepath}") from e
        with open(path.join(source_dir, "compiled_methods.txt"), "w") as fp:
            fp.write("\n".join(list(map("".join, self.compiled_methods.keys()))))

    def archive_compiled_code(self):
        outfile = make_temp_file("-dcc")
        outfile = make_archive(outfile, "zip", self.project_dir)
        return outfile

    def compile_dex(self):
        Logger.info(" Converting...")
        self.symbols = {}
        self.constructors = {}
        dex_analysis = analysis.Analysis()
        native_method_prototype = {}
        compiled_method_code = {}
        errors = []
        for dex in self.dex_files:
            dex_analysis.add(dex)
        for dex in self.dex_files:
            method_filter = MethodFilter(
                self.filter_cfg,
                dex,
                self.skip_synthetic_methods,
                self.allow_init_methods,
            )
            compiler = Dex2C(dex, dex_analysis, self.dynamic_register, obfuscate=self.obfuscate)
            for m in dex.get_methods():
                original = get_method_triple(m)
                status = method_filter.decision(m, self.dynamic_register)
                if status is None:
                    continue
                owner, name, proto = original
                if status != "compile":
                    continue
                try:
                    info = constructors.plan(dex, m) if name == "<init>" else None
                    if name == "<init>" and info is None:
                        continue
                    key = (owner, info.helper if info else name, proto)
                    if key in compiled_method_code:
                        raise ValueError("Duplicate method across DEX files")
                    symbol = JniLongName(*key)
                    if symbol in native_method_prototype:
                        if not self.dynamic_register:
                            raise ValueError("Ambiguous JNI export")
                        symbol = "dcc_overload_%d" % len(compiled_method_code)
                    source, prototype = compiler.get_source_method(m, info, symbol)
                    if not source:
                        raise ValueError("No executable blocks")
                except Exception as e:
                    signature = owner + "->" + name + proto
                    Logger.warning("Cannot convert %s: %s", signature, e, exc_info=True)
                    errors.append("%s: %s" % (signature, e))
                    continue
                if info:
                    self.constructors[original] = info
                self.symbols[key] = symbol
                compiled_method_code[key] = source
                native_method_prototype[symbol] = prototype
        return compiled_method_code, native_method_prototype, errors

    def get_classes_folders(self):
        folders = listdir(path.join(self.decompiled_dir, "smali"))
        folders = [
            path.join(self.decompiled_dir, "smali", folder)
            for folder in folders
            if path.isdir(path.join(self.decompiled_dir, "smali", folder))
            and folder.startswith("classes")
        ]
        return folders

    def get_application_class_file(self, classes_folders, application_name):
        if not application_name == "":
            file_name = application_name.replace(".", sep) + ".smali"
            for classes_folder in classes_folders:
                filePath = path.join(classes_folder, file_name)
                if path.exists(filePath):
                    return filePath
        return ""

    def get_dex_files_and_adjust_mk_files(self):
        supported_abis = {"armeabi-v7a", "arm64-v8a", "x86_64", "x86"}
        depreacated_abis = {"armeabi"}
        available_abis = set()
        pattern_abi, replacement_abi = "", ""
        Logger.info(" Reading dex files")
        if self.is_apk:
            with open(self.input_file, "rb") as f:
                zip_file = ZipFile(BytesIO(f.read()))
            dex_files = [
                dvm.DalvikVMFormat(zip_file.read(dex))
                for dex in filter(
                    lambda x: re.fullmatch(r"classes\d*\.dex", x),
                    zip_file.namelist(),
                )
            ]
            if not self.ignore_app_lib_abis:
                Logger.info(
                    " Adjusting Application.mk file using available abis from apk"
                )
                for file_name in zip_file.namelist():
                    if file_name.startswith("lib/"):
                        abi_name = file_name.split("/")[1].strip()
                        if len(file_name.split("/")) <= 2:
                            continue
                        if abi_name in supported_abis:
                            available_abis.add(abi_name)
                        elif abi_name in depreacated_abis:
                            Logger.warning(
                                " ABI 'armeabi' is depreacated, using 'armeabi-v7a' instead"
                            )
                            available_abis.add("armeabi-v7a")
                        else:
                            raise Exception(
                                f" ABI '{abi_name}' is unsupported, please remove it from apk or use flag --force-keep-libs and try again"
                            )
                if len(available_abis) == 0:
                    Logger.info(
                        " No lib abis found in apk, using the ones defined in Application.mk file"
                    )
                else:
                    pattern_abi = re.compile(r"APP_ABI *:=.*\n")
                    replacement_abi = f"APP_ABI := {' '.join(available_abis)}\n"
        else:
            with open(self.input_file, "rb") as f:
                dex = f.read()
            dex_files = [dvm.DalvikVMFormat(dex)]
            Logger.info(" using abis defined in Application.mk file")
        Logger.info(f" Setting APP_PLATFORM to {self.min_sdk}")
        pattern_platform = re.compile(r"APP_PLATFORM *:=.*\n")
        replacement_platform = f"APP_PLATFORM := {self.min_sdk}\n"
        with open("project/jni/Application.mk", "r+") as f:
            filedata = f.read()
            if pattern_abi:
                match = pattern_abi.search(filedata)
                filedata = filedata.replace(match.group(), replacement_abi)
            match = pattern_platform.search(filedata)
            filedata = filedata.replace(match.group(), replacement_platform)
            f.seek(0)
            f.write(filedata)
            f.truncate()
        pattern = re.compile(r"LOCAL_MODULE *:= *[\w\W]+?\n")
        replacement = f"LOCAL_MODULE := {self.lib_name}\n"
        if not pattern.match(replacement):
            Logger.error(" Invalid lib_name value in dcc.cfg")
            return
        with open("project/jni/Android.mk", "r+") as f:
            android_mk_file = f.read()
            match = pattern.search(android_mk_file)
            filedata = android_mk_file.replace(match.group(), replacement)
            f.seek(0)
            f.write(filedata)
            f.truncate()
        return dex_files

    def write_dummy_dynamic_register(self):
        source_dir = path.join(self.project_dir, "jni", "nc")
        if not path.exists(source_dir):
            makedirs(source_dir)
        filepath = path.join(source_dir, "DynamicRegister.cpp")
        with open(filepath, "w", encoding="utf-8") as fp:
            fp.write(
                '#include "DynamicRegister.h"\n\nconst char *dynamic_register_compile_methods(JNIEnv *env) { return nullptr; }'
            )

    def write_dynamic_register(self):
        source_dir = path.join(self.project_dir, "jni", "nc")
        if not path.exists(source_dir):
            makedirs(source_dir)
        export_list = {}
        # Make export list
        for method_triple in sorted(self.compiled_methods.keys()):
            full_name = self.symbols[method_triple]
            if not full_name in self.method_prototypes:
                raise Exception(
                    "Method %s prototype info could not be found" % full_name
                )
            class_path = method_triple[0][1:-1].replace(".", "/")
            method_name = method_triple[1]
            method_signature = method_triple[2]
            method_native_name = full_name
            method_native_prototype = self.method_prototypes[full_name]
            if not class_path in export_list:
                export_list[class_path] = []  # methods
            export_list[class_path].append(
                (
                    method_name,
                    method_signature,
                    method_native_name,
                    method_native_prototype,
                )
            )
        if len(export_list) == 0:
            Logger.info("No export methods")
            return
        # Generate extern block and export block
        extern_block = []
        export_block = ["\njclass clazz;\n"]
        export_block_template = 'clazz = env->FindClass("%s");\nif (clazz == nullptr)\n    return "Class not found";\n'
        export_block_template += (
            "const JNINativeMethod export_method_%d[] = {\n%s\n};\n"
        )
        export_block_template += "if (env->RegisterNatives(clazz, export_method_%d, %d) != JNI_OK || env->ExceptionCheck()) { env->DeleteLocalRef(clazz); return \"RegisterNatives failed\"; }\n"
        export_block_template += "env->DeleteLocalRef(clazz);\n"
        for index, class_path in enumerate(sorted(export_list.keys())):
            methods = export_list[class_path]
            extern_block.append(
                "\n".join(["extern %s;" % method[3] for method in methods])
            )
            export_methods = ",\n".join(
                [
                    '{(char*)"%s", (char*)"%s", (void *)%s}' % (method[0], method[1], method[2])
                    for method in methods
                ]
            )
            export_block.append(
                export_block_template
                % (class_path, index, export_methods, index, len(methods))
            )
        export_block.append("return nullptr;\n")
        # Write DynamicRegister.cpp
        filepath = path.join(source_dir, "DynamicRegister.cpp")
        with open(filepath, "w", encoding="utf-8") as fp:
            fp.write('#include "DynamicRegister.h"\n\n')
            fp.write("\n".join(extern_block))
            fp.write("\n\nconst char *dynamic_register_compile_methods(JNIEnv *env) {")
            fp.write("\n".join(export_block))
            fp.write("}")

    def main(self):
        if not (self.is_apk or self.is_dex):
            raise ValueError(f"{self.input_file} is not supported")
        if not self.out_file:
            self.out_file = "output.apk" if self.is_apk else "output.zip"
        if not re.fullmatch(r"[A-Za-z0-9_+.-]+", self.lib_name):
            raise ValueError("Invalid library name")
        if not re.fullmatch(r"(?:[A-Za-z_$][\w$]*\.)+[A-Za-z_$][\w$]*", self.custom_loader):
            raise ValueError("Use a fully qualified custom loader class name")
        if self.is_dex:
            self.min_sdk = get_min_sdk_from_dex(self.api)
        self.dex_files = self.get_dex_files_and_adjust_mk_files()
        self.compiled_methods, self.method_prototypes, errors = self.compile_dex()
        if errors:
            Logger.warning(" ================================")
            Logger.warning("\n ".join(errors))
            Logger.warning(" ================================")
        if len(self.compiled_methods) == 0:
            raise RuntimeError("No methods compiled. Check your filter and conversion errors.")
        if self.project_dir:
            if not path.exists(self.project_dir):
                copytree("project", self.project_dir)
            self.write_compiled_methods()
        else:
            self.project_dir = make_temp_dir("dcc-project-")
            rmtree(self.project_dir)
            copytree("project", self.project_dir)
            self.write_compiled_methods()
        if self.dynamic_register:
            self.write_dynamic_register()
        else:
            self.write_dummy_dynamic_register()
        if not self.do_compile:
            move(self.archive_compiled_code(), self.source_archive)
            return
        self.build_project()
        if self.is_dex:
            self.dex_dir = path.join(self.project_dir, "dex")
            if not path.exists(self.dex_dir):
                makedirs(self.dex_dir)
            Logger.info(f" Disassembling {self.input_file}")
            self.decompiled_dir = APKEditor.decompile_dex(self.input_file, self.api)
            self.native_compiled_dexes()
            self.copy_compiled_libs()
            Logger.info(" Assembling smali files")
            output_dex = path.join(self.dex_dir, path.basename(self.input_file))
            APKEditor.compile_dex(self.decompiled_dir, self.api, output_dex)
            make_archive(path.splitext(self.out_file)[0], "zip", self.dex_dir)
            Logger.info(f" Completed: {self.out_file}")
        else:
            self.decompiled_dir = APKEditor.decompile_apk(self.input_file)
            self.native_compiled_dexes()
            self.copy_compiled_libs()
            application_class_name = APKEditor.get_info(self.input_file, "-app-class")
            classes_folders = self.get_classes_folders()
            app_class_file_path = self.get_application_class_file(
                classes_folders, application_class_name
            )
            if application_class_name not in ("", "android.app.Application") and not app_class_file_path:
                raise RuntimeError(f"Cannot locate existing Application {application_class_name} in smali")
            has_app_class = bool(app_class_file_path)
            if not has_app_class or self.force_custom_loader:
                for classes_folder in classes_folders:
                    loader = path.join(
                        classes_folder, self.custom_loader.replace(".", sep) + ".smali"
                    )
                    if path.isfile(loader):
                        raise RuntimeError(
                            f" Custom Loader \033[31m{self.custom_loader}\033[0m already exists in dex.\n"
                        )
                pattern = r'const-string v0, "[\w\W]+"'
                replacement = 'const-string v0, "' + self.lib_name + '"'
                loader_file_path = "loader/Protect.smali"
                temp_loader = make_temp_file("-Loader.smali")
                with open(loader_file_path, "r") as file:
                    filedata = file.read()
                filedata = re.sub(pattern, replacement, filedata)
                filedata = filedata.replace(
                    "Lnc/loader/Protect;",
                    "L" + self.custom_loader.replace(".", "/") + ";",
                )
                with open(temp_loader, "w") as file:
                    file.write(filedata)
                if not has_app_class:
                    Logger.info(
                        "\n Application class not found in the AndroidManifest.xml or doesn't exist in dex, adding \033[32m"
                        + self.custom_loader
                        + "\033[0m\n"
                    )
                    check_call(
                        [
                            "java",
                            "-jar",
                            MANIFEST_EDITOR,
                            path.join(self.decompiled_dir, "AndroidManifest.xml.bin"),
                            self.custom_loader,
                        ],
                        stderr=STDOUT,
                    )
                primary_folder = next((folder for folder in classes_folders
                                       if path.basename(folder) in ("classes", "classes1")),
                                      sorted(classes_folders)[0])
                loader_dir = path.join(
                    primary_folder,
                    self.custom_loader[: self.custom_loader.rfind(".")].replace(
                        ".", sep
                    ),
                )
                if not path.exists(loader_dir):
                    makedirs(loader_dir)
                copy(
                    temp_loader,
                    path.join(
                        primary_folder,
                        self.custom_loader.replace(".", sep) + ".smali",
                    ),
                )
            if has_app_class:
                Logger.info(
                    "\n Application class from AndroidManifest.xml, \033[32m"
                    + application_class_name
                    + "\033[0m\n"
                )
                if self.force_custom_loader:
                    line_to_insert = f"    invoke-static {{}}, L{self.custom_loader.replace('.', '/')};->ensureLoaded()V"
                else:
                    line_to_insert = (
                        f'    const-string v0, "{self.lib_name}"\n'
                        + "    invoke-static {v0}, Ljava/lang/System;->loadLibrary(Ljava/lang/String;)V"
                    )
                code_block_to_append = f"""
                    .method static final constructor <clinit>()V
                        .locals 1
                    {line_to_insert}
                        return-void
                    .end method
                    """
                with open(app_class_file_path, "r") as file:
                    content = file.readlines()
                index = next((i for i, line in enumerate(content)
                              if re.match(r"^\s*\.method\b.*\s<clinit>\(\)V", line)), None)
                if index is None:
                    content.append("\n" + code_block_to_append)
                else:
                    for i in range(index + 1, len(content)):
                        if content[i].strip() == ".end method":
                            raise RuntimeError("Application <clinit> lacks a register directive")
                        match = re.match(r"^\s*\.(locals|registers)\s+(\d+)", content[i])
                        if match:
                            if int(match[2]) == 0:
                                content[i] = f"    .{match[1]} 1\n"
                            content.insert(i + 1, line_to_insert + "\n")
                            break
                    else:
                        raise RuntimeError("Unterminated Application <clinit>")
                with open(app_class_file_path, "w") as file:
                    file.writelines(content)
            # Skip signing and just output the unsigned APK
            unsigned_apk = APKEditor.compile_apk(self.decompiled_dir)
            copy(unsigned_apk, self.out_file)
            Logger.info(f"Completed (unsigned): {self.out_file}")


def is_windows():
    return name == "nt"


def cpu_cnt():
    num_processes = cpu_count()
    if num_processes is None:
        num_processes = 2
    return num_processes


def create_tmp_directory():
    Logger.info(" Creating .tmp folder")
    if not path.exists(".tmp"):
        makedirs(".tmp")


def get_random_str(length=8):
    characters = ascii_letters + digits
    result = "".join(choice(characters) for _ in range(length))
    return result


def make_temp_dir(prefix="dcc"):
    random_str = get_random_str()
    tmp = path.join(".tmp", prefix + random_str)
    while path.exists(tmp) and path.isdir(tmp):
        random_str = get_random_str()
        tmp = path.join(".tmp", prefix + random_str)
    makedirs(tmp)
    return tmp


def make_temp_file(suffix=""):
    random_str = get_random_str()
    tmp = path.join(".tmp", random_str + suffix)
    while path.exists(tmp) and path.isfile(tmp):
        random_str = get_random_str()
        tmp = path.join(".tmp", random_str + suffix)
    open(tmp, "w")
    return tmp


def clean_tmp_directory():
    tmpdir = ".tmp"
    try:
        Logger.info(" Removing .tmp folder")
        rmtree(tmpdir)
    except OSError:
        run(["rd", "/s", "/q", tmpdir], shell=True)


# Removed sign() function as it's no longer needed

def is_apk(name_):
    try:
        apk = ZipFile(name_, mode="r")
        min_sdk = APKEditor.get_info(name_, "-min-sdk-version")
        return (
            all([f in apk.namelist() for f in ("AndroidManifest.xml", "classes.dex")]),
            min_sdk,
        )
    except:
        return False, None


def is_dex(name_):
    pat = re.compile(b"\x64\x65\x78\x0a\x30(\\d\\d)\x00")
    try:
        with open(name_, "rb") as f:
            magic = f.read()[:8]
        match = pat.match(magic)
        return True, get_api_from_dex(int(match.group(1).decode()))
    except:
        return False, None


def get_api_from_dex(ver):
    match ver:
        case 35:
            return "23"
        case 37:
            return "25"
        case 38:
            return "27"
        case 39:
            return "28"
        case 40:
            return "28"
        case _:
            raise Exception()

def get_min_sdk_from_dex(api):
    match api:
        case "23":
            return "21"
        case "25":
            return "24"
        case "27":
            return "26"
        case _:
            return "28"


def backup_jni_project_folder():
    Logger.info(" Backing up jni folder")
    src_path = path.join("project", "jni")
    dest_path = make_temp_dir("jni-")
    copytree(src_path, dest_path, dirs_exist_ok=True)
    return dest_path


def restore_jni_project_folder(src_path):
    Logger.info(" Restoring jni folder")
    dest_path = path.join("project", "jni")
    if path.exists(dest_path) and path.isdir(dest_path):
        rmtree(dest_path)
    copytree(src_path, dest_path)


setrecursionlimit(5000)
if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("-i", "--input", required=True, help="Input apk/dex file path")
    parser.add_argument(
        "-o",
        "--output",
        help="Output file path, default: output.apk for APK, output.zip for DEX",
    )
    strings = parser.add_mutually_exclusive_group()
    strings.add_argument("-p", "--obfuscate", action="store_true", default=None,
                         help="Obfuscate literal strings in converted methods.")
    strings.add_argument("--no-obfuscate", action="store_false", dest="obfuscate",
                         default=None, help="Disable literal obfuscation for this build.")
    parser.add_argument(
        "-d",
        "--dynamic-register",
        action="store_true",
        help="Export native methods using RegisterNatives.",
    )
    parser.add_argument(
        "-f",
        "--filter",
        default="filter.txt",
        help="Method filters configuration file.",
    )
    parser.add_argument(
        "-c",
        "--custom-loader",
        default="nc.loader.Protect",
        help="Loader class, default: nc.loader.Protect",
    )
    parser.add_argument(
        "-r",
        "--force-custom-loader",
        action="store_true",
        help="Force use of custom loader",
    )
    parser.add_argument(
        "-s",
        "--skip-synthetic",
        action="store_true",
        help="Skip synthetic methods in all classes.",
    )
    parser.add_argument(
        "-a", "--allow-init", action="store_true", help="Convert eligible constructor bodies to private native helpers."
    )
    parser.add_argument(
        "-l",
        "--lib-name",
        default="stub",
        help="Lib name, default: stub",
    )
    parser.add_argument(
        "-b", "--no-build", action="store_true", help="Do not build the compiled code"
    )
    parser.add_argument(
        "-k",
        "--force-keep-libs",
        action="store_true",
        help="Forcefully keep the lib abis defined in Application.mk, regardless of the abis already available in the apk",
    )
    parser.add_argument(
        "-e",
        "--source-dir",
        default=None,
        help="The compiled cpp code output directory.",
    )
    parser.add_argument(
        "-z",
        "--project-archive",
        default="project-source.zip",
        help="Converted cpp code, compressed as zip output file. Works with --no-build",
    )
    args = vars(parser.parse_args())
    with open("dcc.cfg") as fp:
        dcc_cfg = load(fp)
    if args["obfuscate"] is None:
        args["obfuscate"] = flag(dcc_cfg.get("obfuscate", False))
    for key in list(args.keys())[1:]:
        if key in dcc_cfg and dcc_cfg[key] and args[key] == parser.get_default(key):
            args[key] = dcc_cfg[key]
        if args[key] is not None:
            Logger.info(f"     {key} = {args[key]}")
    args["allow_init"] = flag(args["allow_init"])
    ndk_build = None
    if not args["no_build"]:
        if not dcc_cfg.get("ndk_dir"):
            raise RuntimeError("Set ndk_dir in dcc.cfg")
        ndk_build = path.join(dcc_cfg["ndk_dir"], "ndk-build.cmd" if is_windows() else "ndk-build")
        if not path.isfile(ndk_build):
            raise FileNotFoundError(ndk_build)
    # Must be invoked first before invoking any other mehtod
    create_tmp_directory()
    # Backing up jni folder because modifications will be made in runtime
    backup_jni_folder_path = backup_jni_project_folder()
    try:
        DCC(args, ndk_build).main()
    except Exception as e:
        Logger.error(" Compile %s failed!" % args["input"], exc_info=True)
        raise SystemExit(1) from e
    finally:
        restore_jni_project_folder(backup_jni_folder_path)
        clean_tmp_directory()
