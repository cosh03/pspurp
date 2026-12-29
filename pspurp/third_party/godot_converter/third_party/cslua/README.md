# CSharp.lua: C# games of Godot 3

- `CoreSystem.Lua/`: the Lua library of [CSharp.lua](https://github.com/yanghuan/CSharp.lua) (Apache-2.0, `LICENSE`), commit
  `e8837f889ab4ee7d5a83d827a8b7dbff7a8c4b9d`, changed by PSPURP: `Array.lua`, `Boolean.lua`, `Convert.lua`, `Core.lua`, `Enum.lua`,
  `Exception.lua`, `Number.lua`, `Random.lua`, `String.lua`, `Type.lua`, `TimeSpan.lua`, `Numerics/Complex.lua`, `Reflection/Assembly.lua`,
  `Threading/Task.lua`. Fixes for Lua 5.1 with 32-bit numbers and for strings that behave as Godot's; the changes in behaviour have a comment "gdrt".
- `gscore/`: `Mathf` and `StringExtensions` of Godot 3.5's C# library (MIT), made into Lua with CSharp.lua. `GsStub.cs`: the two types they need.
- `patches/`: our changes to the compiler.

## Building the tools

The converter finds them in `$CSLUA_HOME` (default `/opt/cslua`):

```sh
export CSLUA_HOME=/opt/cslua; here=$PWD/third_party/cslua
mkdir -p $CSLUA_HOME/refs/3.5; cd $CSLUA_HOME
curl -sSLO https://dot.net/v1/dotnet-install.sh
bash dotnet-install.sh --version 11.0.100-rc.3.26522.148 --install-dir dotnet
git clone https://github.com/yanghuan/CSharp.lua; cd CSharp.lua
git checkout e8837f889ab4ee7d5a83d827a8b7dbff7a8c4b9d
git apply $here/patches/*.diff
../dotnet/dotnet build -c Release CSharp.lua.Launcher
```

`refs/3.5/GodotSharp.dll`: from the Mono version of the Godot 3.5 editor (`GodotSharp/Api/Release/`), for projects that hold no built copy of their own.
