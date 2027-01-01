pragma solidity 0.4.25;
// legacy ÿ byte
contract Old { uint public x; }
pragma solidity ^0.8.0;
contract New { function f() public pure returns (uint) { return 1; } }
pragma solidity ^0.4.24;
contract Bad { function g() public { y = 1; } }
